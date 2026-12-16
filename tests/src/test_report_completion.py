from contextlib import closing
from unittest.mock import Mock
from uuid import uuid4

from arango import ArangoClient
from kombu.exceptions import OperationalError
import pytest
from requests import ReadTimeout

from stixify.web.models import File, Job, JobState, JobType
from stixify.worker import report_completion, tasks


@pytest.fixture
def configured_notice(settings):
    settings.CORE_REPORT_COMPLETION_BASE_URL = "http://backend:8000"
    settings.CORE_REPORT_COMPLETION_TOKEN = "example-token"


@pytest.mark.django_db
@pytest.mark.parametrize("error", [None, "Test processing failure"])
def test_report_notice_only_runs_after_terminal_commit(
    configured_notice, settings, identity, stixifier_profile, monkeypatch,
    django_capture_on_commit_callbacks, error,
):
    settings.CORE_REPORT_COMPLETION_IDENTITIES = {identity.pk}
    file = File.objects.create(identity=identity, profile=stixifier_profile)
    file_id = str(file.pk)
    job = Job.objects.create(type=JobType.REPROCESS_FILES, extra={"file_ids": [file_id]})

    failure = {"code": "test_failure"} if error else None

    def inspect_notice(job_id, report_id):
        persisted = Job.objects.get(pk=job_id)
        assert persisted.state == (JobState.FAILED if error else JobState.COMPLETED)
        assert persisted.completion_time is not None
        assert persisted.extra.get("failure") == failure
        assert report_id == (None if error else f"report--{file_id}")

    schedule = Mock(side_effect=inspect_notice)
    monkeypatch.setattr(tasks, "schedule_hosted_completion", schedule)
    with django_capture_on_commit_callbacks(execute=True):
        tasks.finish_job(job.pk, error, failure=failure)
        tasks.finish_job(job.pk, error, failure={"code": "duplicate"})
        schedule.assert_not_called()
    schedule.assert_called_once_with(str(job.pk), None if error else f"report--{file_id}")


@pytest.mark.django_db
@pytest.mark.parametrize("job_type,enabled", [
    (JobType.IMPORT_FILE, False),
    (JobType.BUILD_CLUSTERS, True),
    (JobType.REPROCESS_FILES, True),
])
def test_disabled_and_non_report_jobs_do_not_schedule_notices(
    configured_notice, settings, monkeypatch, django_capture_on_commit_callbacks, job_type, enabled,
):
    if not enabled:
        settings.CORE_REPORT_COMPLETION_TOKEN = ""
    job = Job.objects.create(type=job_type, extra={"file_ids": [str(uuid4()), str(uuid4())]})
    schedule = Mock()
    monkeypatch.setattr(tasks, "schedule_hosted_completion", schedule)
    with django_capture_on_commit_callbacks(execute=True):
        tasks.finish_job(job.pk)
    schedule.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("scope,required_label,labels,expect_notice", [
    ("empty", "", [], False),
    ("other_team", "benchmark", ["benchmark"], False),
    ("matching_team", "", [], True),
    ("matching_team", "benchmark", [], False),
    ("matching_team", "benchmark", ["benchmark-other"], False),
    ("matching_team", "benchmark", ["unchanged", "benchmark"], True),
])
def test_import_notice_is_scoped_to_allowlisted_identity_and_label(
    configured_notice, settings, identity, stixifier_profile, monkeypatch,
    django_capture_on_commit_callbacks, scope, required_label, labels, expect_notice,
):
    scope_by_case = {
        "empty": set(),
        "other_team": {f"identity--{uuid4()}"},
        "matching_team": {identity.pk},
    }
    settings.CORE_REPORT_COMPLETION_IDENTITIES = scope_by_case[scope]
    settings.CORE_REPORT_COMPLETION_LABEL = required_label
    file = File.objects.create(identity=identity, profile=stixifier_profile, labels=labels)
    job = Job.objects.create(file=file)
    schedule = Mock()
    monkeypatch.setattr(tasks, "schedule_hosted_completion", schedule)

    with django_capture_on_commit_callbacks(execute=True):
        tasks.finish_job(job.pk)

    assert Job.objects.get(pk=job.pk).state == JobState.COMPLETED
    if expect_notice:
        schedule.assert_called_once_with(str(job.pk), f"report--{file.pk}")
    else:
        schedule.assert_not_called()


def test_completion_notice_uses_bounded_authenticated_post(configured_notice, monkeypatch):
    job_id = str(uuid4())
    post = Mock(return_value=Mock(status_code=204))
    monkeypatch.setattr(report_completion.requests, "post", post)
    report_completion.notify_hosted_completion(job_id)
    post.assert_called_once_with(
        f"http://backend:8000/_internal/report-jobs/{job_id}/completed/",
        headers={"Authorization": "Bearer example-token"},
        timeout=(0.5, 1.5),
        allow_redirects=False,
    )


def test_notice_delivery_timeout_is_best_effort(configured_notice, monkeypatch):
    warning = Mock()
    monkeypatch.setattr(report_completion.logger, "warning", warning)
    monkeypatch.setattr(report_completion.requests, "post", Mock(side_effect=ReadTimeout))
    job_id = uuid4()
    report_completion.notify_hosted_completion(job_id)
    warning.assert_called_once_with("Could not send hosted completion notice for job %s", job_id)


@pytest.mark.parametrize("notice_queue", ["", "completion-notices"])
def test_notice_queue_failure_is_best_effort(monkeypatch, settings, notice_queue):
    settings.CORE_REPORT_COMPLETION_QUEUE = notice_queue
    send = Mock(side_effect=OperationalError)
    warning = Mock()
    monkeypatch.setattr(report_completion.logger, "warning", warning)
    monkeypatch.setattr(report_completion.notify_hosted_completion, "apply_async", send)
    job_id = str(uuid4())
    report_completion.schedule_hosted_completion(job_id, None)
    assert send.call_args.kwargs["expires"] == 45
    assert not send.call_args.kwargs["retry"]
    assert send.call_args.kwargs["queue"] == (notice_queue or None)
    warning.assert_called_once_with("Could not queue hosted completion notice for job %s", job_id)


def test_notice_waits_for_all_graph_rows_in_a_delayed_search_view(
    configured_notice, settings, monkeypatch,
):
    name = f"notice_{uuid4().hex}"
    report_id = f"report--{uuid4()}"
    job_id = str(uuid4())
    settings.VIEW_NAME = name
    with closing(ArangoClient(hosts=settings.ARANGODB_HOST_URL)) as client:
        db = client.db(
            f"{settings.ARANGODB_DATABASE}_database",
            username=settings.ARANGODB_USERNAME,
            password=settings.ARANGODB_PASSWORD,
        )
        vertices = db.create_collection(f"{name}_vertices")
        edges = db.create_collection(f"{name}_edges", edge=True)
        db.create_view(name, "arangosearch", properties={
            "commitIntervalMsec": 0,
            "links": {
                vertices.name: {"includeAllFields": True},
                edges.name: {"includeAllFields": True},
            },
        })
        try:
            report = vertices.insert({"id": report_id, "_stixify_report_id": report_id})
            assert report_completion.report_graph_is_visible(report_id)
            relationship_id = f"relationship--{uuid4()}"
            edges.insert({
                "id": relationship_id, "_from": report["_id"], "_to": report["_id"],
                "_stixify_report_id": report_id,
            })

            def visible_ids():
                return set(db.aql.execute(
                    "FOR doc IN @@view SEARCH doc._stixify_report_id == @id RETURN doc.id",
                    bind_vars={"@view": name, "id": report_id},
                ))

            assert visible_ids() == {report_id}

            def send_after_visibility(*args, **kwargs):
                assert visible_ids() == {report_id, relationship_id}
                return Mock(status_code=204)

            post = Mock(side_effect=send_after_visibility)
            monkeypatch.setattr(report_completion.requests, "post", post)
            report_completion.notify_hosted_completion(job_id, report_id)
            post.assert_called_once()
        finally:
            db.delete_view(name)
            db.delete_collection(edges.name)
            db.delete_collection(vertices.name)


def test_stage_sender_is_scoped_and_uses_short_lived_notices(configured_notice, settings, monkeypatch):
    from types import SimpleNamespace

    team = str(uuid4())
    job = uuid4()
    file = SimpleNamespace(identity_id=f"identity--{team}", tlp_level="red", labels=["stage-pilot"])
    send = Mock()
    monkeypatch.setattr(report_completion.notify_hosted_stage, "apply_async", send)

    report_completion.schedule_hosted_stage(job, file, "extracting")
    settings.CORE_REPORT_STAGE_NOTICE_TEAM = team
    settings.CORE_REPORT_STAGE_NOTICE_LABEL = "wrong-label"
    report_completion.schedule_hosted_stage(job, file, "extracting")
    settings.CORE_REPORT_STAGE_NOTICE_LABEL = "stage-pilot"
    file.tlp_level = "clear"
    report_completion.schedule_hosted_stage(job, file, "extracting")
    send.assert_not_called()

    file.tlp_level = "red"
    report_completion.schedule_hosted_stage(job, file, "extracting")
    send.assert_called_once()
    assert send.call_args.args == ((str(job), "extracting"),)
    assert send.call_args.kwargs["expires"] == 10
    assert send.call_args.kwargs["retry"] is False
    send.side_effect = OperationalError
    report_completion.schedule_hosted_stage(job, file, "publishing")


def test_stage_delivery_uses_existing_auth_and_skips_graph_query(configured_notice, monkeypatch):
    job = uuid4()
    post = Mock(return_value=Mock(status_code=204))
    graph_lookup = Mock()
    monkeypatch.setattr(report_completion.requests, "post", post)
    monkeypatch.setattr(report_completion, "report_graph_is_visible", graph_lookup)

    report_completion.notify_hosted_stage(job, "other")
    report_completion.notify_hosted_stage(job, "extracting")
    post.assert_called_once_with(
        f"http://backend:8000/_internal/report-jobs/{job}/stage/extracting/",
        headers={"Authorization": "Bearer example-token"},
        timeout=(0.5, 1.5),
        allow_redirects=False,
    )
    graph_lookup.assert_not_called()
    post.side_effect = ReadTimeout
    report_completion.notify_hosted_stage(job, "publishing")
