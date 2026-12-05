import json
import os
import threading
import time
from contextlib import contextmanager
from unittest.mock import patch
from uuid import uuid4

import pytest
from arango import ArangoClient
from django.core.files.base import ContentFile
from django.db import close_old_connections, connection, transaction

from stixify.web.models import File, Job, JobState, JobType, ObjectValue
from stixify.worker import process_post as worker, upload_lock as upload_lock_module
from stixify.worker.upload_lock import upload_lock

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def benchmark_file(stixifier_profile, identity, settings):
    stixifier_profile.extractions = ["pattern_ipv4_address_only"]
    stixifier_profile.generate_pdf = False
    stixifier_profile.save(update_fields=["extractions", "generate_pdf"])
    file = File.objects.create(
        file=ContentFile(b"Example report references address 192.0.2.1.", name="report.md"),
        mode="md",
        name="ObjectValue contention replay",
        identity=identity,
        profile=stixifier_profile,
    )
    try:
        yield file
    finally:
        # Django's transactional test flush cannot remove the ArangoDB fixtures.
        graph = ArangoClient(hosts=settings.ARANGODB_HOST_URL).db(
            settings.ARANGODB_DATABASE + "_database",
            username=settings.ARANGODB_USERNAME,
            password=settings.ARANGODB_PASSWORD,
        )
        for suffix in ("edge", "vertex"):
            graph.aql.execute(
                "FOR doc IN @@collection FILTER doc._stixify_report_id == @report_id "
                "REMOVE doc IN @@collection",
                bind_vars={
                    "@collection": f"{settings.ARANGODB_COLLECTION}_{suffix}_collection",
                    "report_id": file.report_id,
                },
            )
        graph.aql.execute(
            "FOR doc IN @@view SEARCH doc._stixify_report_id == @report_id "
            "OPTIONS {waitForSync: true} LIMIT 1 RETURN doc._key",
            bind_vars={"@view": settings.VIEW_NAME, "report_id": file.report_id},
        )


@pytest.mark.parametrize("contended", [False, True])
def test_same_report_replay(benchmark_file, contended, settings, monkeypatch):
    redis_url = os.environ.get("STIXIFY_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("Set STIXIFY_TEST_REDIS_URL to run the contention replay")
    settings.CELERY_BROKER_URL = redis_url
    monkeypatch.setattr(upload_lock_module, "UPLOAD_LOCK_KEY", f"stixify:test:upload-lock:{uuid4()}")
    file = benchmark_file
    initial = Job.objects.create(file=file)
    worker.process_post_impl(initial.id)
    initial.refresh_from_db()
    assert initial.state == JobState.COMPLETED, initial.error
    metadata = file.object_values.get(type="ipv4-addr")
    other_file = File.objects.create(
        file=file.file, mode=file.mode, profile=file.profile, identity=file.identity,
    )
    other = ObjectValue.objects.create(
        file=other_file, stix_id=metadata.stix_id, type=metadata.type,
        values=metadata.values,
    )
    job = Job.objects.create(
        file=file, type=JobType.REPROCESS_FILES, extra={"skip_extraction": True},
    )
    lock_seconds = []
    end = []

    @contextmanager
    def timed_lock(job_id):
        with upload_lock(job_id):
            started = time.monotonic()
            yield
            lock_seconds.append(time.monotonic() - started)

    def run():
        close_old_connections()
        started = time.monotonic()
        try:
            worker.process_post_impl(job.id)
        finally:
            end.append(time.monotonic() - started)
            close_old_connections()

    graph_released_while_sql_blocked = None
    with patch.object(worker, "upload_lock", timed_lock):
        if contended:
            with transaction.atomic():
                ObjectValue.objects.select_for_update().get(pk=other.pk)
                blocked = threading.Thread(target=run)
                blocked.start()
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_stat_clear_snapshot()")
                        cursor.execute("""
                            SELECT EXISTS (
                              SELECT 1 FROM pg_stat_activity
                              WHERE datname = current_database()
                              AND wait_event_type = 'Lock'
                              AND query ILIKE 'UPDATE %objectvalue%'
                            )
                        """)
                        if cursor.fetchone()[0]:
                            break
                    time.sleep(0.01)
                else:
                    pytest.fail("worker did not reach the blocked ObjectValue update")
                graph_released_while_sql_blocked = bool(lock_seconds)
                time.sleep(0.75)
            blocked.join(timeout=30)
            assert not blocked.is_alive()
        else:
            run()

    job.refresh_from_db()
    other.refresh_from_db()
    assert job.state == JobState.COMPLETED, job.error
    assert file.object_values.get(type="ipv4-addr").stix_id == metadata.stix_id
    assert other.is_dupe
    print("OBJECTVALUE_BENCH " + json.dumps({
        "contended": contended,
        "job_ms": round(1000 * end[0], 1),
        "arango_slot_ms": round(1000 * lock_seconds[0], 1),
        "slot_released_while_sql_blocked": graph_released_while_sql_blocked,
    }))
    if contended:
        assert graph_released_while_sql_blocked
