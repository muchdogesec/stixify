from unittest.mock import PropertyMock
from datetime import datetime
import io
from pathlib import Path
from unittest.mock import MagicMock, patch, call
import uuid
import httpx
import pytest
from stixify.worker.tasks import job_completed_with_error, new_task, process_post
from stixify.web import models
from dogesec_commons.stixifier.stixifier import StixifyProcessor
from dogesec_commons.stixifier.models import Profile
from django.core.files.base import ContentFile
from django.test import override_settings
from openai import NotFoundError
from txt2stix.txt2stix import Txt2StixData

from stixify.worker import tasks


@pytest.fixture(autouse=True)
def always_eager(celery_eager):
    yield


@pytest.fixture(autouse=True)
def mock_upload_lock():
    # Redis ownership and contention are covered in test_upload_lock.py.
    with patch("stixify.worker.process_post.upload_lock") as lock:
        yield lock


@pytest.mark.django_db
def test_new_task(stixify_job):
    with (
        patch("stixify.worker.tasks.process_post.run") as mock_process_post,
        patch(
            "stixify.worker.tasks.job_completed_with_error.run"
        ) as mock_job_completed_with_error,
    ):
        new_task(stixify_job)
        mock_process_post.assert_called_once_with(stixify_job.id)
        mock_job_completed_with_error.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(("job_type", "expected"), [
    (models.JobType.IMPORT_FILE, {"soft_time_limit": 1800, "time_limit": 1830}),
    (models.JobType.REPROCESS_FILES, {}),
])
def test_new_upload_deadline_is_independent_of_reprocessing(stixify_job, settings, job_type, expected):
    from celery.canvas import Signature

    settings.REPORT_IMPORT_TASK_TIMEOUT_SECONDS = 1800
    settings.REPORT_TASK_TIMEOUT_GRACE_SECONDS = 30
    stixify_job.type = job_type
    with patch.object(Signature, "apply_async", autospec=True) as apply:
        new_task(stixify_job)
    apply.assert_called_once()
    assert apply.call_args.args[0].options == expected


@pytest.mark.django_db
def test_new_task_detached_reprocesses_each_file(stixify_file):
    file_ids = [str(stixify_file.id), str(stixify_file.id)]
    job = models.Job.objects.create(
        type=models.JobType.REPROCESS_FILES,
        extra={
            "file_ids": file_ids,
            "progress": {
                "total_items": 2,
                "processed_items": 0,
                "failed_processes": 0,
                "unprocessed_items": 2,
                "current_file_id": None,
                "current_index": None,
                "stopped_early": False,
                "stop_reason": None,
                "errors": [],
            },
        },
    )
    with (
        patch("stixify.worker.tasks.process_post.run") as mock_process_file,
        patch(
            "stixify.worker.tasks.job_completed_with_error.run"
        ) as mock_completed,
    ):
        new_task(job)

    assert mock_process_file.call_args_list == [
        call(job.id, file_ids[0]),
        call(job.id, file_ids[1]),
    ]
    mock_completed.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("error,budget_failure,code", [
    ("", False, {"code": "file_processing_failed"}),
    ("some error", False, {"code": "file_processing_failed"}),
    ("Paid PDF conversion would exceed the job page limit", True,
     {"code": "pdf_fallback_budget_exceeded", "stage": "file2txt"}),
])
def test_process_post_job__fails(stixify_job, error, budget_failure, code):
    from stixify.worker.pdf_fallback_budget import PDFConversionBudgetExceeded

    exception = PDFConversionBudgetExceeded(error) if budget_failure else ValueError(error)
    with (
        patch(
            "stixify.worker.process_post.StixifyProcessor", side_effect=exception
        ) as mock_stixify_processor_cls,
    ):
        process_post.si(stixify_job.id).delay()
        stixify_job.refresh_from_db()
        assert stixify_job.error == "failed to process file" + (f": {error}" if error else "")
        assert stixify_job.state == models.JobState.FAILED
        assert stixify_job.completion_time is not None
        assert stixify_job.extra["failure"] == code
        assert datetime.fromisoformat(stixify_job.extra["worker_started_at"]) <= stixify_job.completion_time


@pytest.fixture
def fake_stixifier_processor(tmpdir):
    mocked_processor = MagicMock()
    mocked_processor.summary = "Summarized post"
    mocked_processor.md_file.open.return_value = io.BytesIO(b"Generated MD File")
    mocked_processor.incident = None
    mocked_processor.txt2stix_data = Txt2StixData.model_validate(fake_txt2stix_data())
    mocked_processor.md_images = []
    mocked_processor.tmpdir = MagicMock()
    mocked_processor.filename = "test.md"
    return mocked_processor


@pytest.mark.django_db
@pytest.mark.parametrize("provider_code,stage,expected_code", [
    ("model_not_found", "txt2stix", "model_unavailable"),
    ("missing_resource", "txt2stix", "file_processing_failed"),
    ("model_not_found", "file2txt", "file_processing_failed"),
])
def test_process_post_classifies_only_unavailable_extraction_models(
    stixify_job, fake_stixifier_processor, provider_code, stage, expected_code,
):
    response = httpx.Response(404, request=httpx.Request("POST", "https://example.invalid"))
    provider_detail = "Raw provider error must stay out of the classified job message"
    getattr(fake_stixifier_processor, stage).side_effect = NotFoundError(
        provider_detail, response=response, body={"code": provider_code},
    )
    with patch("stixify.worker.process_post.StixifyProcessor", return_value=fake_stixifier_processor):
        process_post.si(stixify_job.id).delay()

    stixify_job.refresh_from_db()
    assert stixify_job.state == models.JobState.FAILED
    assert stixify_job.completion_time is not None
    assert stixify_job.extra["failure"]["code"] == expected_code
    if expected_code == "model_unavailable":
        assert stixify_job.extra["failure"]["stage"] == "txt2stix"
        assert "Contact support to update the profile before retrying" in stixify_job.error
        assert provider_detail not in stixify_job.error
    assert fake_stixifier_processor.upload_to_arango.call_count == 0


@pytest.fixture
def stixify_reprocess_job(stixify_job):
    stixify_job.type = models.JobType.REPROCESS_FILES
    stixify_job.extra = {}
    stixify_job.save(update_fields=["type", "extra"])
    stixify_job.file.set_txt2stix_data(fake_txt2stix_data())
    return stixify_job


@pytest.mark.django_db
def test_process_post_job(stixify_job, fake_stixifier_processor, caplog):
    file = stixify_job.file
    stixify_job.extra = {"existing": "metadata"}
    stixify_job.save(update_fields=["extra"])

    with (
        patch("stixify.worker.process_post.StixifyProcessor") as mock_stixify_processor_cls,
        patch("stixify.worker.process_post.pdf_converter.make_conversion") as mock_convert_pdf,
        patch.object(models.File, "create_embedding") as mock_create_embedding,
    ):
        mock_stixify_processor_cls.return_value = fake_stixifier_processor
        with caplog.at_level("INFO"):
            process_post.si(stixify_job.id).delay()
        stixify_job.refresh_from_db()
        file.refresh_from_db()
        assert stixify_job.state == models.JobState.COMPLETED
        assert stixify_job.completion_time is not None
        worker_started = datetime.fromisoformat(stixify_job.extra["worker_started_at"])
        assert stixify_job.run_datetime <= worker_started <= stixify_job.completion_time
        assert stixify_job.extra["existing"] == "metadata"
        mock_convert_pdf.assert_called_once()
        mock_stixify_processor_cls.assert_called_once()
        mock_stixify_processor_cls.return_value.setup.assert_called_once()
        assert mock_stixify_processor_cls.return_value.setup.call_args[1][
            "extra"
        ] == dict(_stixify_file_id=str(file.id))
        assert file.txt2stix_data["content_check"]["threat_score"] == 8
        assert file.ai_describes_incident == True
        assert file.markdown_file.read() == b"Generated MD File"
        process_stream: io.BytesIO = mock_stixify_processor_cls.call_args[0][0]
        process_stream.seek(0)
        assert process_stream.read() == file.file.read()
        mock_stixify_processor_cls.assert_called_once_with(
            process_stream,
            stixify_job.profile,
            job_id=stixify_job.id,
            file2txt_mode=file.mode,
            report_id=file.id,
        )
        mock_create_embedding.assert_called_once_with(include_non_incident=False)

    for stage in ("queue", "file2txt", "txt2stix", "arango_upload", "embedding", "pdf_conversion"):
        assert f"stage={stage} elapsed_seconds=" in caplog.text


@pytest.mark.django_db
def test_process_post_mhtml_pdf_mode(stixify_job, fake_stixifier_processor):
    stixify_job.refresh_from_db()
    file = stixify_job.file
    file.mode = "mhtml-pdf"
    file.pdf_file = ContentFile(b"PDF content", name="test.pdf")
    file.save()
    with (
        patch("stixify.worker.process_post.StixifyProcessor") as mock_stixify_processor_cls,
        patch("stixify.worker.process_post.pdf_converter.convert_mhtml_to_pdf") as mock_convert_pdf,
    ):
        mock_stixify_processor_cls.return_value = fake_stixifier_processor
        process_post.si(stixify_job.id).delay()
        process_stream: io.BytesIO = mock_stixify_processor_cls.call_args[0][0]
        process_stream.seek(0)
        mock_stixify_processor_cls.assert_called_once_with(
            process_stream,
            stixify_job.profile,
            job_id=stixify_job.id,
            file2txt_mode="pdf",
            report_id=file.id,
        )
        assert process_stream.read() == b"PDF content"


@pytest.mark.django_db
def test_process_post_reprocess_skip_extraction_no_existing_data(
    stixify_reprocess_job, fake_stixifier_processor
):
    file = stixify_reprocess_job.file
    stixify_reprocess_job.extra = {"skip_extraction": True}
    stixify_reprocess_job.save(update_fields=["extra"])
    file.markdown_file.save("test.md", io.BytesIO(b"test content"))
    file.txt2stix_data = None
    file.save(update_fields=["markdown_file", "txt2stix_data"])

    with patch("stixify.worker.process_post.StixifyProcessor") as mock_stixify_processor_cls:
        mock_stixify_processor_cls.return_value = fake_stixifier_processor
        new_task(stixify_reprocess_job)
        stixify_reprocess_job.refresh_from_db()
        assert "no existing extraction data" in stixify_reprocess_job.error
        assert stixify_reprocess_job.state == models.JobState.FAILED
        assert (
            stixify_reprocess_job.file.markdown_file.read() == b"test content"
        ), "File should not be removed if reprocess fails"


def fake_txt2stix_data():
    return Txt2StixData.model_validate(
        dict(
            content_check=dict(
                threat_score=8,
                describes_incident=True,
                explanation="some explanation",
                incident_classification=["class1", "class2"],
                summary="some summary",
            )
        )
    )


@pytest.mark.django_db
def test_process_post_reprocess_skip_extraction_uses_existing_data(
    stixify_reprocess_job, fake_stixifier_processor
):
    file = stixify_reprocess_job.file
    file.markdown_file.save("test.md", io.BytesIO(b"test content"))
    file.save(update_fields=["markdown_file", "txt2stix_data"])
    stixify_reprocess_job.extra = {"skip_extraction": True}
    stixify_reprocess_job.save(update_fields=["extra"])

    with (
        patch("stixify.worker.process_post.StixifyProcessor") as mock_stixify_processor_cls,
        patch("stixify.worker.process_post.pdf_converter.make_conversion") as mock_convert_pdf,
        patch.object(models.File, "create_embedding") as mock_create_embedding,
        patch.object(models.File, "process_file", new_callable=PropertyMock) as open_original,
    ):
        mock_stixify_processor_cls.return_value = fake_stixifier_processor
        new_task(stixify_reprocess_job)
        open_original.assert_not_called()
        assert fake_stixifier_processor.output_md == "test content"
        fake_stixifier_processor.file2txt.assert_not_called()
        fake_stixifier_processor.txt2stix.assert_called_once()
        fake_stixifier_processor.write_bundle.assert_called_once()
        fake_stixifier_processor.upload_to_arango.assert_called_once()
        mock_convert_pdf.assert_not_called()
        mock_create_embedding.assert_called_once()



@pytest.mark.django_db
def test_process_post_reprocess_skip_extraction_acquires_lock(
    stixify_reprocess_job, fake_stixifier_processor, mock_upload_lock
):
    file = stixify_reprocess_job.file
    file.markdown_file.save("test.md", io.BytesIO(b"test content"))
    file.save(update_fields=["markdown_file", "txt2stix_data"])
    stixify_reprocess_job.extra = {"skip_extraction": True}
    stixify_reprocess_job.save(update_fields=["extra"])

    with (
        patch("stixify.worker.process_post.StixifyProcessor") as mock_stixify_processor_cls,
        patch.object(models.File, "create_embedding") as mock_create_embedding,
    ):
        mock_stixify_processor_cls.return_value = fake_stixifier_processor
        process_post.si(stixify_reprocess_job.id).delay()

        mock_upload_lock.assert_called_once_with(uuid.UUID(str(stixify_reprocess_job.id)))
        mock_upload_lock.return_value.__exit__.assert_called_once_with(None, None, None)
        fake_stixifier_processor.upload_to_arango.assert_called_once()


@pytest.mark.django_db
def test_process_post_lock_timeout_fails_job(
    stixify_reprocess_job, fake_stixifier_processor, mock_upload_lock
):
    file = stixify_reprocess_job.file
    file.markdown_file.save("test.md", io.BytesIO(b"test content"))
    file.save(update_fields=["markdown_file", "txt2stix_data"])

    with (
        patch("stixify.worker.process_post.StixifyProcessor") as mock_stixify_processor_cls,
        patch.object(models.File, "create_embedding") as mock_create_embedding,
    ):
        mock_stixify_processor_cls.return_value = fake_stixifier_processor

        mock_upload_lock.return_value.__enter__.side_effect = TimeoutError("upload slot busy")
        process_post(stixify_reprocess_job.id)

    stixify_reprocess_job.refresh_from_db()
    assert stixify_reprocess_job.state == models.JobState.FAILED
    assert stixify_reprocess_job.completion_time is not None
    assert "upload slot busy" in stixify_reprocess_job.error
    fake_stixifier_processor.upload_to_arango.assert_not_called()



@pytest.mark.django_db
def test_process_post_reprocess_with_profile_switch(
    stixify_reprocess_job, fake_stixifier_processor, stixifier_profile
):
    new_profile = Profile.objects.create(
        name="new-test-profile",
        extractions=stixifier_profile.extractions,
        extract_text_from_image=stixifier_profile.extract_text_from_image,
        defang=stixifier_profile.defang,
        relationship_mode=stixifier_profile.relationship_mode,
        ai_settings_relationships=stixifier_profile.ai_settings_relationships,
        ai_settings_extractions=stixifier_profile.ai_settings_extractions,
        ai_content_check_provider=stixifier_profile.ai_content_check_provider,
        ai_create_attack_flow=stixifier_profile.ai_create_attack_flow,
    )
    stixify_reprocess_job.extra = {
        "skip_extraction": False,
        "profile_id": str(new_profile.pk),
    }
    stixify_reprocess_job.save(update_fields=["extra"])

    with (
        patch("stixify.worker.process_post.StixifyProcessor") as mock_stixify_processor_cls,
        patch.object(models.File, "create_embedding") as mock_create_embedding,
    ):
        mock_stixify_processor_cls.return_value = fake_stixifier_processor
        process_post.si(stixify_reprocess_job.id).delay()
        stixify_reprocess_job.file.refresh_from_db()
        fake_stixifier_processor.file2txt.assert_called_once()
        fake_stixifier_processor.txt2stix.assert_called_once()
        assert str(stixify_reprocess_job.file.profile_id) == str(new_profile.pk)
        assert mock_stixify_processor_cls.call_args.args[1] == new_profile
        mock_create_embedding.assert_called_once()


@pytest.mark.django_db
def test_process_post_with_incident(stixify_job, fake_stixifier_processor, tmpdir):
    fake_stixifier_processor.txt2stix_data.content_check.describes_incident = True
    fake_stixifier_processor.tmpdir = Path(tmpdir)


    with (
        patch("stixify.worker.process_post.StixifyProcessor") as mock_stixify_processor_cls,
        patch.object(models.File, "create_embedding") as mock_create_embedding,
        patch("stixify.worker.process_post.pdf_converter.make_conversion") as mock_convert_pdf,

    ):
        mock_convert_pdf.side_effect = lambda input_path, output_path: output_path.write_bytes(b"PDF content")
        mock_stixify_processor_cls.return_value = fake_stixifier_processor
        new_task(stixify_job)
        mock_create_embedding.assert_called_once_with(include_non_incident=False)
        mock_convert_pdf.assert_called_once_with("test.md", fake_stixifier_processor.tmpdir/"converted_pdf.pdf")
        file = models.File.objects.get(pk=stixify_job.file_id)
        assert file.ai_describes_incident is True
        assert file.ai_incident_summary == "some explanation"
        assert file.ai_incident_classification == ["class1", "class2"]


@pytest.mark.parametrize(
    "settings_value",
    [
        True,
        False,
    ],
)
@pytest.mark.django_db
def test_process_post__creates_embedding(
    stixify_job, fake_stixifier_processor, settings_value, settings
):
    settings.CREATE_EMBEDDING_INCLUDE_NON_INCIDENT = settings_value
    with (
        patch("stixify.worker.process_post.StixifyProcessor") as mock_stixify_processor_cls,
        patch.object(models.File, "create_embedding") as mock_create_embedding,
        patch("stixify.worker.process_post.pdf_converter.make_conversion") as mock_convert_pdf,
    ):
        mock_stixify_processor_cls.return_value = fake_stixifier_processor
        process_post.si(stixify_job.id).delay()

        mock_create_embedding.assert_called_once_with(
            include_non_incident=settings_value
        )


@pytest.mark.django_db
def test_process_post_full(stixify_job, cleanup_report_graph):
    cleanup_report_graph(stixify_job.file.report_id)
    with patch("stixify.worker.process_post.pdf_converter.make_conversion") as mock_convert_pdf:
        mock_convert_pdf.side_effect = lambda input_path, output_path: output_path.write_bytes(b"%PDF-1.4")
        process_post.si(stixify_job.id).delay()
        file = models.File.objects.get(pk=stixify_job.file_id)
        stixify_job.refresh_from_db()
        assert stixify_job.error == None, stixify_job.error
        assert tuple(file.archived_pdf.read(4)) == (0x25, 0x50, 0x44, 0x46)


@pytest.mark.django_db
def test_job_completed_with_error__failed(stixify_job):
    stixify_job.error = "failed"
    stixify_job.save()
    file_id = stixify_job.file.pk
    job_completed_with_error(stixify_job.id)
    stixify_job.refresh_from_db()
    assert stixify_job.file == None
    assert stixify_job.state == models.JobState.FAILED
    with pytest.raises(models.File.DoesNotExist):
        models.File.objects.get(pk=file_id)
    assert stixify_job.completion_time != None


@pytest.mark.django_db
def test_job_completed_with_error__success(stixify_job):
    file_id = uuid.UUID(stixify_job.file.pk)
    job_completed_with_error(stixify_job.id)
    stixify_job.refresh_from_db()
    assert stixify_job.file.pk == file_id
    assert stixify_job.state == models.JobState.COMPLETED
    assert stixify_job.completion_time != None


def detached_reprocess_job(file_ids, **options):
    progress = {
        "total_items": len(file_ids),
        "processed_items": 0,
        "failed_processes": 0,
        "unprocessed_items": len(file_ids),
        "current_file_id": None,
        "current_index": None,
        "stopped_early": False,
        "stop_reason": None,
        "errors": [],
    }
    return models.Job.objects.create(
        type=models.JobType.REPROCESS_FILES,
        extra={"file_ids": file_ids, "progress": progress, **options},
    )


@pytest.mark.django_db
def test_detached_reprocess_updates_progress(
    stixify_file, fake_stixifier_processor
):
    job = detached_reprocess_job([str(stixify_file.id)], skip_extraction=False)
    with (
        patch("stixify.worker.process_post.StixifyProcessor") as processor_class,
        patch.object(models.File, "create_embedding"),
    ):
        processor_class.return_value = fake_stixifier_processor
        process_post(job.id, stixify_file.id)

    job.refresh_from_db()
    assert job.extra["progress"] == {
        "total_items": 1,
        "processed_items": 1,
        "failed_processes": 0,
        "unprocessed_items": 0,
        "current_file_id": None,
        "current_index": None,
        "stopped_early": False,
        "stop_reason": None,
        "errors": [],
    }


@pytest.mark.django_db
@override_settings(REPROCESS_MAX_FAILED_PROCESSES=10)
def test_detached_reprocess_stops_after_ten_failures(stixify_file):
    file_ids = [str(stixify_file.id)] * 11
    job = detached_reprocess_job(file_ids, skip_extraction=False)

    with patch(
        "stixify.worker.process_post.StixifyProcessor", side_effect=ValueError("bad file")
    ) as processor_class:
        for file_id in file_ids:
            process_post(job.id, file_id)

    job.refresh_from_db()
    progress = job.extra["progress"]
    assert processor_class.call_count == 10
    assert progress["processed_items"] == 0
    assert progress["failed_processes"] == 10
    assert progress["unprocessed_items"] == 1
    assert progress["stopped_early"] is True
    assert progress["stop_reason"] == "failure_limit_reached"
    assert len(progress["errors"]) == 10
    assert set(progress["errors"][0]) == {"file_id", "message"}

    job_completed_with_error(job.id)
    job.refresh_from_db()
    assert job.state == models.JobState.FAILED
    assert job.error == "failed to reprocess 10 file(s)"
    assert job.extra["progress"]["current_file_id"] is None


@pytest.mark.django_db
def test_detached_reprocess_is_failed_when_one_file_fails(
    stixify_file, fake_stixifier_processor
):
    file_ids = [str(stixify_file.id), str(stixify_file.id)]
    job = detached_reprocess_job(file_ids, skip_extraction=False)

    with (
        patch(
            "stixify.worker.process_post.StixifyProcessor",
            side_effect=[ValueError("bad file"), fake_stixifier_processor],
        ),
        patch.object(models.File, "create_embedding"),
    ):
        for file_id in file_ids:
            process_post(job.id, file_id)
    job_completed_with_error(job.id)

    job.refresh_from_db()
    assert job.state == models.JobState.FAILED
    assert job.extra["progress"]["processed_items"] == 1
    assert job.extra["progress"]["failed_processes"] == 1
    assert job.extra["progress"]["unprocessed_items"] == 0


@pytest.mark.django_db
def test_reprocess_restores_object_values_after_failure(
    stixify_file, fake_stixifier_processor, mock_upload_lock
):
    original = models.ObjectValue.objects.create(
        file=stixify_file,
        stix_id="indicator--11111111-1111-4111-8111-111111111111",
        type="indicator",
        values={"name": "original"},
    )
    job = detached_reprocess_job([str(stixify_file.id)], skip_extraction=False)
    fake_stixifier_processor.upload_to_arango.side_effect = RuntimeError("upload failed")

    with (
        patch("stixify.worker.process_post.StixifyProcessor") as processor_class,
        patch.object(models.File, "create_embedding"),
    ):
        processor_class.return_value = fake_stixifier_processor
        process_post(job.id, stixify_file.id)

    restored = models.ObjectValue.objects.get(
        file=stixify_file, stix_id=original.stix_id
    )
    assert restored.values == {"name": "original"}
    assert mock_upload_lock.return_value.__exit__.call_args.args[0] is RuntimeError
    job.refresh_from_db()
    assert job.state == models.JobState.FAILED
    assert job.completion_time is not None


@pytest.mark.django_db
def test_processing_failure_survives_cleanup_failure(stixify_job):
    from requests.exceptions import SSLError

    def failed_cleanup(report_id):
        # Status is durable before the signal tries to delete external data.
        stixify_job.refresh_from_db()
        assert stixify_job.state == models.JobState.FAILED
        assert stixify_job.completion_time is not None
        raise RuntimeError("Arango is unavailable")

    with (
        patch("stixify.worker.process_post.StixifyProcessor", side_effect=SSLError("unexpected EOF")),
        patch("stixify.web.views.ReportView.remove_report", side_effect=failed_cleanup),
    ):
        result = process_post.apply(args=(stixify_job.id,))

    stixify_job.refresh_from_db()
    assert result.successful()
    assert stixify_job.state == models.JobState.FAILED
    assert stixify_job.completion_time is not None
    assert stixify_job.error == "failed to process file: unexpected EOF"


@pytest.mark.django_db
def test_unexpected_task_failure_finishes_job(stixify_reprocess_job):
    with patch("stixify.worker.process_post.process_post_impl", side_effect=RuntimeError("worker setup failed")):
        result = process_post.apply(kwargs={"job_id": stixify_reprocess_job.id}, throw=False)

    stixify_reprocess_job.refresh_from_db()
    assert result.failed()
    assert stixify_reprocess_job.state == models.JobState.FAILED
    assert stixify_reprocess_job.completion_time is not None
    assert "worker setup failed" in stixify_reprocess_job.error
    assert stixify_reprocess_job.file is not None


@pytest.mark.django_db
def test_broker_submission_failure_finishes_job(stixify_reprocess_job):
    with patch.object(process_post, "apply_async", side_effect=ConnectionError("broker offline")):
        with pytest.raises(ConnectionError, match="broker offline"):
            new_task(stixify_reprocess_job)

    stixify_reprocess_job.refresh_from_db()
    assert stixify_reprocess_job.state == models.JobState.FAILED
    assert stixify_reprocess_job.completion_time is not None
    assert "broker offline" in stixify_reprocess_job.error


@pytest.mark.django_db
@pytest.mark.parametrize("state", [models.JobState.COMPLETED, models.JobState.FAILED, models.JobState.CANCELED])
def test_terminal_job_is_not_processed_or_finalized_again(stixify_reprocess_job, state):
    error = None if state == models.JobState.COMPLETED else "terminal reason"
    stixify_reprocess_job.state = state
    stixify_reprocess_job.error = error
    stixify_reprocess_job.completion_time = tasks.timezone.now()
    stixify_reprocess_job.save()
    completion_time = stixify_reprocess_job.completion_time

    with patch("stixify.worker.process_post.StixifyProcessor") as processor:
        process_post(stixify_reprocess_job.id)
        job_completed_with_error(stixify_reprocess_job.id)
        tasks.record_task_failure((stixify_reprocess_job.id,), {}, RuntimeError("late callback"))

    processor.assert_not_called()
    stixify_reprocess_job.refresh_from_db()
    assert stixify_reprocess_job.state == state
    assert stixify_reprocess_job.completion_time == completion_time
    assert stixify_reprocess_job.error == error


@pytest.mark.django_db
def test_unexpected_batch_failure_stops_remaining_files(stixify_file):
    job = detached_reprocess_job([str(stixify_file.id)] * 2)
    with patch("stixify.worker.process_post.process_post_impl", side_effect=RuntimeError("setup failed")) as process_impl:
        with pytest.raises(RuntimeError, match="setup failed"):
            new_task(job)

    process_impl.assert_called_once()
    job.refresh_from_db()
    assert job.state == models.JobState.FAILED
    assert job.completion_time is not None
    assert job.extra["progress"]["stopped_early"] is True
    assert job.extra["progress"]["stop_reason"] == "task_failed"
    assert job.extra["progress"]["unprocessed_items"] == 2


@pytest.mark.django_db
@override_settings(REPROCESS_MAX_FAILED_PROCESSES=1)
def test_resumed_batch_at_failure_limit_finishes(stixify_file):
    job = detached_reprocess_job([str(stixify_file.id)] * 2)
    job.state = models.JobState.PROCESSING
    job.extra["progress"]["failed_processes"] = 1
    job.error = "failed to process file: bad file"
    job.save()

    with patch("stixify.worker.process_post.StixifyProcessor") as processor:
        process_post(job.id, stixify_file.id)

    processor.assert_not_called()
    job.refresh_from_db()
    assert job.state == models.JobState.FAILED
    assert job.completion_time is not None
    assert job.extra["progress"]["stopped_early"] is True
    assert job.extra["progress"]["stop_reason"] == "failure_limit_reached"
    assert job.extra["progress"]["unprocessed_items"] == 1


@pytest.mark.django_db
def test_object_values_published_after_upload_lock(
    stixify_job, fake_stixifier_processor, mock_upload_lock,
):
    from stixify.web.values.values import process_uploaded_objects_hook

    file = stixify_job.file
    value = {
        "_stixify_report_id": file.report_id,
        "id": "ipv4-addr--11111111-1111-4111-8111-111111111111",
        "type": "ipv4-addr",
        "value": "192.0.2.1",
    }

    def upload():
        process_uploaded_objects_hook(None, None, [value, value])
        assert not file.object_values.exists()

    fake_stixifier_processor.upload_to_arango.side_effect = upload
    def release(*args):
        assert not file.object_values.exists()

    mock_upload_lock.return_value.__exit__.side_effect = release
    file.profile.generate_pdf = False
    file.profile.save(update_fields=["generate_pdf"])
    with (
        patch("stixify.worker.process_post.StixifyProcessor", return_value=fake_stixifier_processor),
        patch.object(models.File, "create_embedding"),
    ):
        process_post(stixify_job.id)

    stixify_job.refresh_from_db()
    assert stixify_job.state == models.JobState.COMPLETED, stixify_job.error
    assert file.object_values.get().stix_id == value["id"]


@pytest.mark.django_db
def test_object_value_replacement_promotes_surviving_duplicate(stixify_file):
    from stixify.web.values.values import replace_object_values

    other_file = models.File.objects.create(
        file=stixify_file.file, profile=stixify_file.profile,
        identity=stixify_file.identity, mode=stixify_file.mode,
    )
    metadata = {
        "stix_id": "ipv4-addr--11111111-1111-4111-8111-111111111111",
        "type": "ipv4-addr",
        "values": {"value": "192.0.2.1"},
    }
    models.ObjectValue.objects.create(file=stixify_file, **metadata)
    survivor = models.ObjectValue.objects.create(file=other_file, is_dupe=True, **metadata)

    replace_object_values(stixify_file, {})

    survivor.refresh_from_db()
    assert not survivor.is_dupe


@pytest.mark.django_db
def test_object_value_replacement_rolls_back_on_insert_failure(stixify_file):
    from stixify.web.values.values import replace_object_values

    original = models.ObjectValue.objects.create(
        file=stixify_file,
        stix_id="ipv4-addr--11111111-1111-4111-8111-111111111111",
        type="ipv4-addr",
        values={"value": "192.0.2.1"},
    )
    replacement = {
        "stix_id": "ipv4-addr--22222222-2222-4222-8222-222222222222",
        "type": "ipv4-addr",
        "values": {"value": "192.0.2.2"},
    }
    with (
        patch("stixify.web.values.values.persist_object_values", side_effect=RuntimeError("insert failed")),
        pytest.raises(RuntimeError, match="insert failed"),
    ):
        replace_object_values(stixify_file, {replacement["stix_id"]: replacement})

    assert stixify_file.object_values.get().pk == original.pk


@pytest.mark.parametrize("file_count,queue_name,expected", [
    (1, "bulk-test", None),
    (2, "", None),
    (2, "bulk-test", "bulk-test"),
])
@pytest.mark.django_db
def test_bulk_routing_sets_queue_on_every_chain_step(settings, file_count, queue_name, expected):
    from types import SimpleNamespace

    ids = [str(uuid.uuid4()) for _ in range(file_count)]
    job = SimpleNamespace(
        id=uuid.uuid4(), type=models.JobType.REPROCESS_FILES, extra={"file_ids": ids},
    )
    settings.BULK_REPROCESS_QUEUE = queue_name
    with patch("stixify.worker.tasks.chain") as make_chain:
        new_task(job)
    steps = make_chain.call_args.args
    assert [step.args for step in steps] == [(job.id, file_id) for file_id in ids]
    assert [step.options.get("queue") for step in steps] == [expected] * file_count


@pytest.mark.django_db
@pytest.mark.parametrize("global_enabled,pilot_identity,label,expected", [
    (False, "", "", False),
    (False, "matching", "", False),
    (False, "", "pilot", False),
    (False, "other", "pilot", False),
    (False, "matching", "pilo", False),
    (False, "matching", "pilot", True),
    (True, "", "", True),
])
def test_reprocess_checkpoint_pilot_matches_identity_and_exact_label(
    settings, stixify_file, global_enabled, pilot_identity, label, expected,
):
    from stixify.worker.process_post import _reprocess_checkpoints_enabled

    stixify_file.labels = ["pilot", "other-label"]
    settings.REPROCESS_STAGE_CHECKPOINTS = global_enabled
    settings.REPROCESS_CHECKPOINT_PILOT_IDENTITY = (
        stixify_file.identity_id if pilot_identity == "matching" else pilot_identity
    )
    settings.REPROCESS_CHECKPOINT_PILOT_LABEL = label

    assert _reprocess_checkpoints_enabled(stixify_file) is expected


@pytest.mark.django_db
@pytest.mark.parametrize("failure_stage", ["txt2stix", "write_bundle"])
@pytest.mark.parametrize("scoped_pilot", [False, True])
def test_failed_reprocess_resumes_at_first_incomplete_stage(
    stixify_file, tmp_path, settings, failure_stage, scoped_pilot,
):
    from stixify.worker.process_post import _process_file

    settings.REPROCESS_STAGE_CHECKPOINTS = not scoped_pilot
    if scoped_pilot:
        stixify_file.labels = ["checkpoint-pilot"]
        settings.REPROCESS_CHECKPOINT_PILOT_IDENTITY = stixify_file.identity_id
        settings.REPROCESS_CHECKPOINT_PILOT_LABEL = "checkpoint-pilot"
    settings.INPUT_TOKEN_LIMIT = 10000
    stixify_file.profile.ignore_image_refs = True
    source = tmp_path / "report.md"
    source.write_text("# Unchanged source")
    first_job = models.Job.objects.create(
        file=stixify_file, type=models.JobType.REPROCESS_FILES, state=models.JobState.PROCESSING,
    )

    def processor():
        return MagicMock(
            filename=source, profile=stixify_file.profile, file2txt_mode="md",
            output_md="# Converted source", txt2stix_data=fake_txt2stix_data(),
        )

    failed_processor = processor()
    getattr(failed_processor, failure_stage).side_effect = RuntimeError("interrupted")
    with pytest.raises(RuntimeError, match="interrupted"):
        _process_file(failed_processor, first_job, stixify_file)
    first_job.state = models.JobState.FAILED
    first_job.save(update_fields=["state"])

    retry = models.Job.objects.create(file=stixify_file, type=models.JobType.REPROCESS_FILES)
    resumed_processor = processor()
    _process_file(resumed_processor, retry, stixify_file)

    resumed_processor.file2txt.assert_not_called()
    if failure_stage == "txt2stix":
        resumed_processor.txt2stix.assert_called_once_with()
    else:
        resumed_processor.txt2stix.assert_called_once_with(fake_txt2stix_data())
    resumed_processor.write_bundle.assert_called_once()
    assert models.ReprocessCheckpoint.objects.get(file=stixify_file).job == retry


@pytest.mark.django_db
def test_reprocess_checkpoint_rejects_different_source_and_profile(stixify_file, tmp_path, settings):
    from stixify.worker import reprocess_checkpoint

    source = tmp_path / "original.md"
    source.write_text("Original bytes")
    profile = stixify_file.profile
    processor = MagicMock(filename=source, profile=profile, file2txt_mode="md")
    job = models.Job.objects.create(
        file=stixify_file, type=models.JobType.REPROCESS_FILES, state=models.JobState.FAILED,
    )
    original = reprocess_checkpoint.checkpoint_fingerprint(processor)
    reprocess_checkpoint.save_checkpoint(stixify_file, job, original, "Equivalent markdown")

    source.write_text("Changed bytes")
    assert reprocess_checkpoint.checkpoint_fingerprint(processor) != original
    source.write_text("Original bytes")
    profile.ai_settings_extractions = ["openai:gpt-6-luna"]
    different_profile = reprocess_checkpoint.checkpoint_fingerprint(processor)
    assert reprocess_checkpoint.load_checkpoint(stixify_file, job, different_profile) == (None, None)


@pytest.mark.django_db
def test_checkpoint_round_trip_omits_null_model_fields(stixify_job):
    from stixify.worker import reprocess_checkpoint

    extraction = Txt2StixData.model_construct(relationships=None, attack_flow=None)
    fingerprint = "a" * 64
    reprocess_checkpoint.save_checkpoint(
        stixify_job.file, stixify_job, fingerprint, "Processed text", extraction,
    )

    markdown, restored = reprocess_checkpoint.load_checkpoint(
        stixify_job.file, stixify_job, fingerprint,
    )
    assert markdown == "Processed text"
    assert isinstance(restored, Txt2StixData)


@pytest.mark.parametrize("stored,expected", [(False, False), (True, True), ("False", False), ("True", True)])
def test_reprocess_reads_current_and_legacy_boolean_values(stored, expected):
    from stixify.worker.process_post import _reprocess_skips_extraction

    job = models.Job(extra={"skip_extraction": stored})
    assert _reprocess_skips_extraction(job) is expected



def test_tracks_provider_usage_across_successful_and_failed_extraction(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from stixify.worker.process_post import _track_extraction_usage

    usage = {"provider": "openai", "model": "gpt-6-luna",
             "input_tokens": 15, "output_tokens": 4}

    @contextmanager
    def collect(sink):
        nonlocal record
        record = sink
        yield

    record = None

    monkeypatch.setattr("stixify.worker.process_post.collect_provider_usage", collect)
    job = SimpleNamespace(extra={"existing": True})

    with _track_extraction_usage(job):
        pass
    assert job.extra == {"existing": True}

    with _track_extraction_usage(job):
        record(dict(usage, cached_input_tokens=3))
    with pytest.raises(RuntimeError, match="failed after a provider reply"):
        with _track_extraction_usage(job):
            record(usage)
            raise RuntimeError("failed after a provider reply")

    assert job.extra == {
        "existing": True,
        "extraction_provider_usage": [{
            "provider": "openai", "model": "gpt-6-luna", "responses": 2,
            "input_tokens": 30, "output_tokens": 8, "cached_input_tokens": 3,
            "responses_with_cached_tokens": 1,
        }],
    }



@pytest.mark.django_db
@pytest.mark.parametrize("use_local", [False, True])
def test_pdf_provider_billing_limit_records_safe_terminal_failure(stixify_job, settings, use_local):
    from file2txt.parsers.marker_file_parser import MarkerAPIError
    from stixify.worker.pdf_fallback_budget import PDFProviderBillingLimit

    report = stixify_job.file
    report.mode = "pdf"
    report.save(update_fields=["mode"])
    settings.LOCAL_PDF_PROFILE_IDS = {str(report.profile_id)} if use_local else set()
    with (
        patch("stixify.worker.process_post.StixifyProcessor") as processor,
        patch("stixify.worker.local_pdf.convert_opted_in_pdf", side_effect=PDFProviderBillingLimit()),
    ):
        processor.return_value.profile = report.profile
        processor.return_value.file2txt.side_effect = MarkerAPIError("HTTP 402: raw provider error")
        process_post.si(stixify_job.id).delay()

    stixify_job.refresh_from_db()
    assert stixify_job.state == models.JobState.FAILED
    assert stixify_job.extra["failure"] == {"code": "pdf_provider_billing_limit", "stage": "file2txt"}
    assert "provider budget" in stixify_job.error
    assert "raw provider error" not in stixify_job.error



@pytest.mark.django_db
@pytest.mark.parametrize("route", ["marker-request", "marker-poll", "fast"])
def test_pdf_provider_timeout_records_safe_terminal_failure(stixify_job, settings, route):
    from file2txt.parsers.marker_file_parser import MarkerAPIError
    from requests.exceptions import ReadTimeout
    from stixify.worker.pdf_fallback_budget import PDFProviderTimeout

    report = stixify_job.file
    report.mode = "pdf"
    report.save(update_fields=["mode"])
    settings.LOCAL_PDF_PROFILE_IDS = {str(report.profile_id)} if route == "fast" else set()
    marker_error = MarkerAPIError("Timed out waiting for Marker conversion")
    if route == "marker-request":
        marker_error = MarkerAPIError("Marker POST request timed out")
        marker_error.__cause__ = ReadTimeout("internal request URL")
    with (
        patch("stixify.worker.process_post.StixifyProcessor") as processor,
        patch("stixify.worker.local_pdf.convert_opted_in_pdf", side_effect=PDFProviderTimeout()),
    ):
        processor.return_value.profile = report.profile
        processor.return_value.file2txt.side_effect = marker_error
        process_post.si(stixify_job.id).delay()

    stixify_job.refresh_from_db()
    assert stixify_job.state == models.JobState.FAILED
    assert stixify_job.extra["failure"] == {"code": "pdf_provider_timeout", "stage": "file2txt"}
    assert "provider did not respond" in stixify_job.error
    assert "internal request URL" not in stixify_job.error


@pytest.mark.django_db
def test_import_reports_durable_stages_without_overwriting_terminal_state(stixify_job):
    from stixify.worker.process_post import _process_file, _set_import_stage

    job = stixify_job
    job.state = models.JobState.PROCESSING
    job.extra = {"worker_started_at": "2026-12-13T00:00:00Z"}
    job.save(update_fields=["state", "extra"])
    processor = MagicMock()
    processor.profile = job.file.profile

    def assert_stage(expected):
        observed = models.Job.objects.get(pk=job.pk)
        assert observed.extra["report_stage"] == expected
        assert observed.extra["worker_started_at"] == "2026-12-13T00:00:00Z"

    processor.file2txt.side_effect = lambda: assert_stage("converting")
    processor.txt2stix.side_effect = lambda: assert_stage("extracting")
    processor.write_bundle.side_effect = lambda bundle: assert_stage("publishing")
    _process_file(processor, job, job.file)
    assert_stage("publishing")

    models.Job.objects.filter(pk=job.pk).update(state=models.JobState.CANCELED)
    _set_import_stage(job, job.file, "extracting")
    job.refresh_from_db()
    assert job.state == models.JobState.CANCELED
    assert job.extra["report_stage"] == "publishing"


@pytest.mark.django_db
@override_settings(OBSTRACTS_IMPORT_QUEUE="replay")
def test_obstracts_replays_saved_object_without_provider_or_conversion(stixify_job, cleanup_report_graph, settings):
    cleanup_report_graph(stixify_job.file.report_id)
    file = stixify_job.file
    file.obstracts_post_id = uuid.uuid4()
    file.markdown_file.save("source.md", ContentFile(b"Saved IP 192.0.2.1"))
    file.txt2stix_data = {"extractions": {"pattern": [
        {"type": "pattern_ipv4_address_only", "value": "192.0.2.1", "id": "ex_0"},
        {"type": "pattern_ipv4_address_only", "value": "192.0.2.2", "id": "ex_1", "error": "old error"},
        {"type": "pattern_ipv4_address_only", "value": "", "id": "ex_2", "error": "source failure"},
    ]}, "relationships": {"relationships": [
        {"source_ref": "ex_0", "target_ref": "ex_1", "relationship_type": "related-to"},
        {"source_ref": "ex_0", "target_ref": "ex_2", "relationship_type": "related-to"}
    ]}}
    file.save()
    file.txt2stix_data["navigator_layer"] = [{
        "domain": "enterprise-attack",
        "metadata": [{"name": "report_id", "value": "report--source"}],
        "techniques": [{"techniqueID": "T1505.001", "score": 74, "comment": "Saved evidence"}],
    }]
    file.save(update_fields=["txt2stix_data"])
    file.profile.ai_settings_extractions = ["openai:example"]
    file.profile.ai_settings_relationships = "openai:example"
    file.profile.ai_content_check_provider = "openai:example"
    file.profile.ai_create_attack_flow = True
    file.profile.ai_create_attack_navigator_layer = True
    file.profile.save()
    with (
        patch("txt2stix.txt2stix.parse_model") as provider,
        patch("txt2stix.txt2stix.extraction_phase") as extraction,
        patch("txt2stix.attack_flow.extract_attack_flow_and_navigator") as flow,
        patch("stixify.web.models.compute_embedding_for_document") as embedding,
        patch.object(StixifyProcessor, "file2txt") as conversion,
    ):
        new_task(stixify_job)
        stixify_job.refresh_from_db()
        assert stixify_job.state == "completed", stixify_job.error
        file.refresh_from_db()
        file.create_embedding(force=True)
        for spy in (provider, extraction, flow, embedding, conversion):
            spy.assert_not_called()
        assert file.object_values.filter(type="ipv4-addr", values__value="192.0.2.1").exists()
        with file.markdown_file.open("rb") as source:
            assert source.read() == b"Saved IP 192.0.2.1"
        assert file.profile.ai_create_attack_flow
        assert file.txt2stix_data["relationships"]["relationships"][0]["target_ref"] == "ex_1"
        assert file.txt2stix_data["relationships"]["relationships"][1]["target_ref"] == "ex_2"
        items = file.txt2stix_data["extractions"]["pattern"]
        assert not items[1].get("error")
        assert items[2]["error"] == "source failure"
        layer, = file.txt2stix_data["navigator_layer"]
        assert layer["metadata"] == [{"name": "report_id", "value": file.report_id}]
        assert layer["techniques"][0]["score"] == 74
        assert layer["techniques"][0]["comment"] == "Saved evidence"

    from arango import ArangoClient
    db = ArangoClient(hosts=settings.ARANGODB_HOST_URL).db(
        settings.ARANGODB_DATABASE + "_database", username=settings.ARANGODB_USERNAME,
        password=settings.ARANGODB_PASSWORD,
    )
    report_id = file.report_id

    def markers(kind):
        return list(db.aql.execute(
            "FOR doc IN @@collection FILTER doc._stixify_report_id == @id RETURN doc._obstracts_import",
            bind_vars={"@collection": f"{settings.ARANGODB_COLLECTION}_{kind}_collection", "id": report_id},
        ))

    for kind in ("edge", "vertex"):
        assert set(markers(kind)) == {True}
    # Deletion must not depend on the asynchronous search index.
    with override_settings(VIEW_NAME="unavailable_search_view"):
        file.delete()
    assert markers("edge") == markers("vertex") == []


@pytest.mark.django_db
@pytest.mark.parametrize("raw", [None, {}, {"extractions": {}, "unknown": True}])
def test_obstracts_missing_or_incompatible_data_never_extracts(stixify_file, raw):
    from stixify.worker.process_post import _process_file

    stixify_file.obstracts_post_id = uuid.uuid4()
    stixify_file.txt2stix_data = raw
    processor = MagicMock()
    with pytest.raises(ValueError):
        _process_file(processor, models.Job(), stixify_file)
    processor.file2txt.assert_not_called()
    processor.txt2stix.assert_not_called()


@pytest.mark.django_db
def test_obstracts_bulk_replay_queue_is_mandatory(settings, stixify_file):
    from types import SimpleNamespace

    stixify_file.obstracts_post_id = uuid.uuid4()
    stixify_file.save()
    ids = [str(uuid.uuid4()), str(stixify_file.pk)]
    job = SimpleNamespace(id=uuid.uuid4(), type=models.JobType.REPROCESS_FILES, extra={"file_ids": ids})
    settings.BULK_REPROCESS_QUEUE = "ordinary"
    settings.OBSTRACTS_IMPORT_QUEUE = ""
    with pytest.raises(RuntimeError):
        new_task(job)
    settings.OBSTRACTS_IMPORT_QUEUE = "isolated"
    with patch("stixify.worker.tasks.chain") as make_chain:
        new_task(job)
    assert [step.options["queue"] for step in make_chain.call_args.args] == ["ordinary", "isolated"]


@pytest.mark.django_db
def test_obstracts_rejects_unresolved_relationship(stixify_file):
    from stixify.worker.process_post import _replay_obstracts

    stixify_file.markdown_file.save("source.md", ContentFile(b"Example"))
    stixify_file.txt2stix_data = {
        "extractions": {},
        "relationships": {"relationships": [
            {"source_ref": "missing", "target_ref": "missing2", "relationship_type": "related-to"}
        ]},
    }
    processor = MagicMock()
    processor.profile = stixify_file.profile
    with pytest.raises(ValueError, match="Unresolved"):
        _replay_obstracts(processor, stixify_file)
    processor.bundler.add_ai_relationship.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("version", ["18.0", "19.1"])
def test_obstracts_validates_flow_against_saved_taxonomy(stixify_file, monkeypatch, version):
    from txt2stix.attack_flow import get_techniques_from_extracted_objects, validate_flow_references
    from txt2stix.retriever import STIXObjectRetriever
    from stixify.worker.process_post import _replay_obstracts

    monkeypatch.setenv("CTIBUTLER_BASE_URL", "https://example.invalid")
    client = STIXObjectRetriever()
    stixify_file.markdown_file.save("source.md", ContentFile(b"Saved evidence"))
    stixify_file.txt2stix_data = {
        "extractions": {"ai": [{"type": "ai_mitre_attack_enterprise", "value": "T1027", "id": "ex_0"}]},
        "navigator_layer": [{
            "domain": "enterprise-attack", "versions": {"attack": version},
            "techniques": [{"techniqueID": "T1027", "tactic": "defense-evasion"}],
        }],
        "attack_flow": {
            "success": True, "tactic_selection": [["T1027", "defense-evasion"]],
            "items": [{"position": 0, "name": "Observed action", "description": "Saved evidence",
                       "attack_technique_id": "T1027"}],
        },
    }

    def catalog(endpoint, query_params):
        assert query_params == {"attack_version": version}
        tactic = "defense-evasion" if version == "18.0" else "stealth"
        if "attack_type=Tactic" in endpoint:
            return [{"x_mitre_shortname": tactic, "external_references": [{"external_id": "TA0005"}]}]
        return [{
            "type": "attack-pattern", "name": "Obfuscated Files or Information",
            "external_references": [{"source_name": "mitre-attack", "external_id": "T1027"}],
            "x_mitre_domains": ["enterprise-attack"],
            "kill_chain_phases": [{"kill_chain_name": "mitre-attack", "phase_name": tactic}],
        }]

    def rebuild(data, *, strict):
        assert strict
        tactics = {"enterprise-attack": client.get_attack_tactics("enterprise")}
        techniques = get_techniques_from_extracted_objects(client.get_attack_object("enterprise", "T1027"), tactics)
        data.attack_flow = validate_flow_references(data.attack_flow, techniques, tactics)

    processor = MagicMock()
    processor.profile = stixify_file.profile
    processor.txt2stix.side_effect = rebuild
    processor.bundler.id_map = {"ex_0": ["technique"]}
    with patch.object(client, "_retrieve_objects", side_effect=catalog):
        if version == "18.0":
            _replay_obstracts(processor, stixify_file)
        else:
            with pytest.raises(ValueError, match="saved ATT&CK"):
                _replay_obstracts(processor, stixify_file)


@pytest.mark.django_db
def test_obstracts_retries_only_catalog_read(stixify_file):
    from requests import Response
    from txt2stix.retriever import STIXObjectRetriever
    from stixify.worker.process_post import _replay_obstracts

    stixify_file.markdown_file.save("source.md", ContentFile(b"Example"))
    stixify_file.txt2stix_data = {"extractions": {}}
    processor = MagicMock()
    processor.profile = stixify_file.profile
    client = STIXObjectRetriever("vulmatch")
    unavailable, restored = Response(), Response()
    unavailable.status_code = 503
    restored.status_code = 200
    restored._content = b'{"objects":[],"total_results_count":0}'

    def rebuild(data, *, strict):
        assert strict
        assert client.get_cve_objects(["CVE-2026-12345"]) == {}

    processor.txt2stix.side_effect = rebuild
    with patch.object(client.session, "get", side_effect=[unavailable, restored]) as get, \
            patch("txt2stix.catalog_retry.time.sleep") as sleep:
        _replay_obstracts(processor, stixify_file)
    assert get.call_count == 2
    sleep.assert_called_once_with(3)
    processor.txt2stix.assert_called_once()
