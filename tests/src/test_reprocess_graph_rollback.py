import os
from time import monotonic, sleep
from uuid import uuid4

from celery.contrib.testing.worker import start_worker
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from dogesec_commons.stixifier.models import Profile
import pytest

from stixify.web.models import File, Job, ObjectValue
from stixify.worker import process_post, upload_lock
from stixify.worker.celery import app
from stixify.worker.report_completion import report_graph_is_visible


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("stage", ["metadata", "index"])
def test_postgres_failure_preserves_graph(
    client, identity, stixifier_profile, monkeypatch, settings, tmp_path, stage, cleanup_report_graph,
):
    broker = os.environ.get("STIXIFY_TEST_REDIS_URL")
    if not broker:
        pytest.skip("Set STIXIFY_TEST_REDIS_URL to exercise a real worker")
    settings.CELERY_BROKER_URL = broker
    settings.MEDIA_ROOT = tmp_path
    settings.REPROCESS_STAGE_CHECKPOINTS = True
    original_profile = stixifier_profile
    original_profile.generate_pdf = False
    original_profile.save(update_fields=["generate_pdf"])
    candidate = Profile.objects.create(
        name="Candidate pattern example", extractions=["pattern_url"],
        relationship_mode="standard", generate_pdf=False, defang=True,
    )
    fail = tmp_path / "fail-after-arango"
    replace = process_post.replace_object_values
    persist = File.set_txt2stix_data
    error = f"Simulated PostgreSQL {stage} write failure"

    def write_values(*args, **kwargs):
        if stage == "index" and fail.exists():
            raise RuntimeError(error)
        return replace(*args, **kwargs)

    def write_metadata(*args, **kwargs):
        if stage == "metadata" and fail.exists():
            raise RuntimeError(error)
        return persist(*args, **kwargs)

    monkeypatch.setattr(File, "set_txt2stix_data", write_metadata)
    monkeypatch.setattr(process_post, "replace_object_values", write_values)
    queue = "post-graph-failure-" + uuid4().hex
    monkeypatch.setattr(upload_lock, "UPLOAD_LOCK_KEY", queue)
    monkeypatch.setitem(app.conf, "task_default_queue", queue)
    monkeypatch.setitem(app.conf, "broker_url", broker)

    def wait_for_terminal(response):
        assert response.status_code == 201, response.content
        job = Job.objects.get(pk=response.data["id"])
        deadline = monotonic() + 15
        while job.completion_time is None and monotonic() < deadline:
            sleep(0.05)
            job.refresh_from_db()
        assert job.completion_time is not None
        return job

    connections.close_all()
    with start_worker(app, pool="prefork", concurrency=1, queues=[queue], perform_ping_check=False, shutdown_timeout=30):
        uploaded = wait_for_terminal(client.post("/api/v1/files/", data={
            "name": "Cross-database failure fixture",
            "file": SimpleUploadedFile("fixture.md", b"# Example\n\nHost docs.example.org and IP 203.0.113.24. URL https://example.org/Evidence.\n"),
            "mode": "md", "profile_id": original_profile.id,
            "identity_id": identity.id, "tlp_level": "red",
        }))
        assert uploaded.state == "completed", uploaded.error
        file = uploaded.file
        cleanup_report_graph(file.report_id)
        object_path = f"/api/v1/reports/{file.report_id}/objects/?page_size=500&visible_to={identity.id}"

        def graph():
            response = client.get(object_path)
            assert response.status_code == 200
            return {obj["id"]: obj for obj in response.json()["objects"]}

        def snapshots():
            response = client.get(object_path)
            assert response.status_code == 200
            result = []
            for item in response.json()["objects"]:
                if item["id"] != file.report_id:
                    continue
                result.append({"modified": item["modified"], "refs": sorted(item["object_refs"]),
                               "profile": [x.get("external_id") for x in item.get("external_references", [])
                                           if x.get("source_name") == "stixify_profile_id"]})
            return result

        assert report_graph_is_visible(file.report_id)
        previous_versions = snapshots()
        previous_graph = graph()
        assert previous_graph
        previous_index = set(ObjectValue.objects.filter(file=file).values_list("stix_id", flat=True))
        fail.touch()
        interrupted = wait_for_terminal(client.patch(
            f"/api/v1/files/{file.id}/reprocess/",
            data={"profile_id": str(candidate.id), "skip_extraction": False},
            content_type="application/json",
        ))
        assert interrupted.state == "failed"
        assert error in str(interrupted.extra)
        assert report_graph_is_visible(file.report_id)
        failed_versions = snapshots()
        assert failed_versions == previous_versions
        next_graph = graph()
        file.refresh_from_db()
        assert set(previous_graph) == set(next_graph)
        assert previous_index == set(ObjectValue.objects.filter(file=file).values_list("stix_id", flat=True))
        assert str(file.profile_id) == str(original_profile.id)
        fail.unlink()
        succeeded = wait_for_terminal(client.patch(
            f"/api/v1/files/{file.id}/reprocess/",
            data={"profile_id": str(candidate.id), "skip_extraction": False},
            content_type="application/json",
        ))
        assert succeeded.state == "completed", succeeded.error
        assert report_graph_is_visible(file.report_id)
        assert any(str(candidate.id) in row["profile"] for row in snapshots())
        file.refresh_from_db()
        assert str(file.profile_id) == str(candidate.id)
