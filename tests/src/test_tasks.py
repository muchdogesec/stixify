import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from billiard.einfo import ExceptionWithTraceback
from celery.app.trace import build_tracer
from celery.canvas import Signature
from celery.exceptions import WorkerLostError
from celery.worker.request import Request

from stixify.worker.tasks import process_post
from stixify.worker import tasks
from stixify.web import models


def test_process_post_delegates_to_process_post_impl(monkeypatch):
    process_post_impl = Mock(return_value="job-id")
    process_post_module = ModuleType("stixify.worker.process_post")
    process_post_module.process_post_impl = process_post_impl
    monkeypatch.setitem(
        sys.modules, "stixify.worker.process_post", process_post_module
    )

    assert process_post.run("job-id", "file-id", "extra") == "job-id"
    process_post_impl.assert_called_once_with("job-id", "file-id", "extra")
    assert process_post.name == "stixify.worker.tasks.process_post"


def job_request(job_id):
    request = object.__new__(tasks.JobRequest)
    request._args = (job_id,)
    request._kwargs = {}
    return request


@pytest.mark.django_db
@pytest.mark.parametrize("wrapped", [False, True])
def test_worker_loss_records_failure(stixify_job, wrapped):
    stixify_job.type = models.JobType.REPROCESS_FILES
    stixify_job.save(update_fields=["type"])
    exception = WorkerLostError("worker exited unexpectedly")
    if wrapped:
        exception = ExceptionWithTraceback(exception, "traceback")
    with patch.object(Request, "on_failure"):
        job_request(stixify_job.id).on_failure(SimpleNamespace(exception=exception))

    stixify_job.refresh_from_db()
    assert stixify_job.state == models.JobState.FAILED
    assert stixify_job.completion_time is not None
    assert stixify_job.error == "The worker stopped before the report finished. You can retry the report."
    assert stixify_job.extra["failure"] == {"code": "worker_lost"}


@pytest.mark.django_db
@pytest.mark.parametrize("soft", [False, True])
def test_worker_timeout_records_only_hard_failure(stixify_job, soft):
    stixify_job.type = models.JobType.REPROCESS_FILES
    stixify_job.save(update_fields=["type"])
    with patch.object(Request, "on_timeout"):
        job_request(stixify_job.id).on_timeout(soft, 300)

    stixify_job.refresh_from_db()
    if soft:
        assert stixify_job.state == models.JobState.PENDING
        assert stixify_job.completion_time is None
    else:
        assert stixify_job.state == models.JobState.FAILED
        assert stixify_job.completion_time is not None
        assert "300" in stixify_job.error


@pytest.mark.django_db
def test_chain_publish_failure_records_terminal_status(stixify_job):
    from stixify.worker.celery import app

    stixify_job.type = models.JobType.REPROCESS_FILES
    stixify_job.save(update_fields=["type"])
    tracer = build_tracer(process_post.name, process_post, app=app, eager=False)
    task_id = "2704dd88-54a1-4e49-b577-96e8d266ce38"
    request = {
        "id": task_id,
        "chain": [process_post.si(stixify_job.id, stixify_job.file_id)],
    }
    with (
        patch("stixify.worker.process_post.process_post_impl", return_value=stixify_job.id),
        patch.object(Signature, "apply_async", side_effect=ConnectionError("broker offline")),
        pytest.warns(RuntimeWarning, match="Exception raised outside body"),
    ):
        tracer(task_id, (stixify_job.id,), {}, request)

    stixify_job.refresh_from_db()
    assert stixify_job.state == models.JobState.FAILED
    assert stixify_job.completion_time is not None
    assert "broker offline" in stixify_job.error


def test_file_task_uses_configured_deadlines(settings):
    expected_soft = settings.REPORT_TASK_TIMEOUT_SECONDS or None
    expected_hard = (
        expected_soft + settings.REPORT_TASK_TIMEOUT_GRACE_SECONDS if expected_soft else None
    )
    assert process_post.soft_time_limit == expected_soft
    assert process_post.time_limit == expected_hard


def test_soft_timeout_names_the_innermost_stage():
    from celery.exceptions import SoftTimeLimitExceeded
    from stixify.worker.process_post import _time_stage

    with pytest.raises(TimeoutError, match="deadline during file2txt"):
        with _time_stage("job-id", "file-id", "outer"):
            with _time_stage("job-id", "file-id", "file2txt"):
                raise SoftTimeLimitExceeded()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("soft_limit,expected", [
    (1, "deadline during file2txt"),
    (None, "worker deadline"),
])
def test_prefork_deadline_finishes_report_job(stixify_job, monkeypatch, soft_limit, expected):
    import os
    from time import monotonic, sleep
    from uuid import uuid4

    from celery import Celery
    from celery.contrib.testing.worker import start_worker
    from django.db import connections

    from stixify.worker import process_post as processing
    from stixify.worker.celery import app

    recovery_job = models.Job.objects.create(type=models.JobType.REPROCESS_FILES)

    def exercise_conversion(job_id, *args):
        if job_id == str(recovery_job.pk):
            try:
                tasks.finish_job(job_id)
            finally:
                connections.close_all()
            return
        with processing._time_stage(job_id, "fixture", "file2txt"):
            sleep(15)

    def wait_for_completion(job):
        deadline = monotonic() + 12
        while monotonic() < deadline:
            job.refresh_from_db()
            if job.completion_time is not None:
                return
            sleep(0.1)
        pytest.fail(f"Job {job.pk} did not reach a terminal state")

    record_failure = tasks.record_task_failure

    def record_failure_and_close_connection(*args):
        try:
            return record_failure(*args)
        finally:
            # The embedded worker runs in its own thread and owns this connection.
            connections.close_all()

    stixify_job.type = models.JobType.REPROCESS_FILES
    stixify_job.save(update_fields=["type"])
    monkeypatch.setattr(tasks, "record_task_failure", record_failure_and_close_connection)
    monkeypatch.setattr(processing, "process_post_impl", exercise_conversion)
    broker_url = os.environ["STIXIFY_TEST_REDIS_URL"]
    monkeypatch.setenv("CELERY_BROKER_URL", broker_url)
    queue = f"stixify-deadline-{uuid4()}"
    connections.close_all()

    try:
        # Earlier tests may have initialized the application producer pool with another broker.
        with Celery("report-deadline-test", broker=broker_url, set_as_current=False) as worker_app:
            report_task = worker_app.task(base=tasks.JobTask, shared=False)(process_post.run)
            with start_worker(
                worker_app, pool="prefork", concurrency=1, queues=[queue],
                perform_ping_check=False, shutdown_timeout=30,
            ):
                report_task.apply_async(
                    (str(stixify_job.id),), queue=queue, time_limit=3, soft_time_limit=soft_limit,
                )
                wait_for_completion(stixify_job)
                # A hard timeout replaces the child. Verify it can process the next report.
                report_task.apply_async((str(recovery_job.pk),), queue=queue, time_limit=10)
                wait_for_completion(recovery_job)
    finally:
        app.set_current()
        app.set_default()

    assert recovery_job.state == models.JobState.COMPLETED
    assert stixify_job.state == models.JobState.FAILED
    assert stixify_job.completion_time is not None
    assert expected in stixify_job.error
    assert stixify_job.extra["failure"] == (
        {"code": "stage_deadline_exceeded", "stage": "file2txt"}
        if soft_limit else {"code": "worker_deadline_exceeded"}
    )


@pytest.mark.django_db
def test_only_unstarted_imports_exceeding_queue_deadline_are_expired(settings):
    from datetime import timedelta

    settings.REPORT_IMPORT_QUEUE_TIMEOUT_SECONDS = 60
    old_import = models.Job.objects.create()
    running = models.Job.objects.create(state=models.JobState.PROCESSING)
    bulk = models.Job.objects.create(type=models.JobType.REPROCESS_FILES)
    fresh = models.Job.objects.create()
    models.Job.objects.filter(pk__in=[old_import.pk, running.pk, bulk.pk]).update(
        run_datetime=tasks.timezone.now() - timedelta(minutes=5),
    )

    tasks.expire_pending_report_imports()

    old_import.refresh_from_db()
    assert old_import.state == models.JobState.FAILED
    assert old_import.error == tasks.QUEUE_TIMEOUT_ERROR
    assert old_import.extra["failure"] == {"code": "queue_deadline_exceeded"}
    assert old_import.completion_time is not None
    for job, expected in ((running, models.JobState.PROCESSING), (bulk, models.JobState.PENDING),
                          (fresh, models.JobState.PENDING)):
        job.refresh_from_db()
        assert job.state == expected


@pytest.mark.django_db
def test_worker_does_not_start_an_import_queued_past_deadline(stixify_job, settings):
    from datetime import timedelta

    settings.REPORT_IMPORT_QUEUE_TIMEOUT_SECONDS = 60
    models.Job.objects.filter(pk=stixify_job.pk).update(
        run_datetime=tasks.timezone.now() - timedelta(minutes=5),
    )
    with patch("stixify.worker.process_post.StixifyProcessor") as processor:
        process_post(stixify_job.pk)

    stixify_job.refresh_from_db()
    assert stixify_job.state == models.JobState.FAILED
    assert stixify_job.error == tasks.QUEUE_TIMEOUT_ERROR
    assert stixify_job.extra["failure"] == {"code": "queue_deadline_exceeded"}
    processor.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_worker_claim_and_pending_expiry_are_mutually_exclusive(settings):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from django.db import connections

    settings.REPORT_IMPORT_QUEUE_TIMEOUT_SECONDS = 0
    job = models.Job.objects.create()
    barrier = Barrier(2)

    def claim():
        try:
            barrier.wait(timeout=5)
            return tasks.claim_report_import(job, tasks.timezone.now())
        finally:
            connections.close_all()

    def expire():
        try:
            barrier.wait(timeout=5)
            tasks._expire_pending_import(job.pk)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        claiming = workers.submit(claim)
        expiry = workers.submit(expire)
        was_claimed = claiming.result(timeout=10)
        expiry.result(timeout=10)

    job.refresh_from_db()
    assert job.state == (models.JobState.PROCESSING if was_claimed else models.JobState.FAILED)
    assert bool(job.completion_time) is not was_claimed
    assert ("worker_started_at" in (job.extra or {})) is was_claimed


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("job_type", [models.JobType.IMPORT_FILE, models.JobType.REPROCESS_FILES])
def test_unavailable_broker_finishes_job_without_worker_start(stixify_job, monkeypatch, job_type):
    from socket import socket

    from celery import Celery
    from kombu.exceptions import OperationalError

    stixify_job.type = job_type
    stixify_job.save(update_fields=["type"])
    with socket() as refused:
        refused.bind(("127.0.0.1", 0))
        broker = f"redis://127.0.0.1:{refused.getsockname()[1]}/0"
        monkeypatch.setenv("CELERY_BROKER_URL", broker)
        # Use a fresh producer pool. Earlier prefork tests opened a good
        # Redis connection that must not satisfy this failure probe.
        with Celery("broker-outage-test", broker=broker, set_as_current=False) as isolated_app:
            @isolated_app.task(shared=False)
            def report_task(*args):
                return None

            monkeypatch.setattr(tasks, "process_post", report_task)
            with pytest.raises(OperationalError):
                tasks.new_task(stixify_job)

    stixify_job.refresh_from_db()
    assert stixify_job.state == models.JobState.FAILED
    assert stixify_job.completion_time is not None
    assert "worker_started_at" not in (stixify_job.extra or {})
    assert stixify_job.extra["failure"] == {"code": "job_queue_unavailable"}
    assert stixify_job.error == "The job queue was unavailable. You can retry the report."
    if job_type == models.JobType.REPROCESS_FILES:
        assert stixify_job.file_id is not None
    else:
        assert stixify_job.file_id is None


@pytest.mark.django_db
@pytest.mark.parametrize("withdrawal", [False, True])
def test_rebuild_dispatch_uses_report_runtime_budget(stixify_file, settings, withdrawal):
    settings.REPORT_IMPORT_TASK_TIMEOUT_SECONDS = 180
    settings.REPORT_TASK_TIMEOUT_GRACE_SECONDS = 20
    options = {"withdrawal_operation_id": "fixture"} if withdrawal else {}
    job = tasks.create_reprocessing_job([stixify_file.pk], options, dispatch=False)

    with patch.object(tasks, "chain") as chain:
        tasks.new_task(job)

    (step,) = chain.call_args.args
    chain.return_value.apply_async.assert_called_once()
    assert step.options.get("soft_time_limit") == (180 if withdrawal else None)
    assert step.options.get("time_limit") == (200 if withdrawal else None)
