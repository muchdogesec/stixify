import logging
import uuid
from datetime import timedelta
from billiard.einfo import ExceptionWithTraceback
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from stixify.web.models import Job
from stixify.web import models
from celery import Task, chain, shared_task, signals
from celery.exceptions import TimeLimitExceeded, WorkerLostError
from celery.worker.request import Request
from kombu.exceptions import OperationalError
from stixify.web.values.statistics import build_data_and_add_to_cache

from stixify.worker import helpers
from stixify.worker.report_completion import schedule_hosted_completion


POLL_INTERVAL = 1
TERMINAL_STATES = (
    models.JobState.COMPLETED, models.JobState.FAILED, models.JobState.CANCELED,
)


QUEUE_UNAVAILABLE_ERROR = "The job queue was unavailable. You can retry the report."
QUEUE_TIMEOUT_ERROR = "Report processing did not start before its queue deadline. Submit the report again to retry."
WITHDRAWAL_QUEUE_TIMEOUT_ERROR = "The RED rebuild did not start before its queue deadline. Retry the withdrawal."
DEFAULT_WITHDRAWAL_QUEUE_TIMEOUT_SECONDS = 300



def finish_job(job_id, error=None, *, failure=None, pending_only=False):
    """Persist completion before attempting cleanup of external resources."""
    with transaction.atomic():
        job = Job.objects.select_for_update().get(pk=job_id)
        if pending_only and job.state != models.JobState.PENDING:
            return
        if job.state in TERMINAL_STATES and job.completion_time is not None:
            return
        if error:
            job.error = job.error or error
        if failure:
            job.extra = job.extra or {}
            job.extra.setdefault("failure", failure)
        if job.type == models.JobType.REPROCESS_FILES and (job.extra or {}).get("progress"):
            progress = job.extra["progress"]
            progress["current_file_id"] = None
            progress["current_index"] = None
            progress["unprocessed_items"] = max(
                0,
                progress["total_items"]
                - progress["processed_items"]
                - progress["failed_processes"],
            )
            if error and progress["unprocessed_items"]:
                progress["stopped_early"] = True
                progress["stop_reason"] = "task_failed"
            elif progress["failed_processes"]:
                job.error = f"failed to reprocess {progress['failed_processes']} file(s)"
        job.state = models.JobState.FAILED if job.error else models.JobState.COMPLETED
        job.completion_time = timezone.now()
        job.save(update_fields=["state", "error", "extra", "completion_time"])
        if (
            job.type in (models.JobType.IMPORT_FILE, models.JobType.REPROCESS_FILES)
            and not (job.extra or {}).get("withdrawal_operation_id")
            and settings.CORE_REPORT_COMPLETION_BASE_URL
            and settings.CORE_REPORT_COMPLETION_TOKEN
            and settings.CORE_REPORT_COMPLETION_IDENTITIES
        ):
            file_id = job.file_id
            if job.type == models.JobType.REPROCESS_FILES and file_id is None:
                files = (job.extra or {}).get("file_ids", [])
                if len(files) == 1:
                    file_id = files[0]
            eligible_files = models.File.objects.filter(
                pk=file_id, identity_id__in=settings.CORE_REPORT_COMPLETION_IDENTITIES,
            )
            if settings.CORE_REPORT_COMPLETION_LABEL:
                eligible_files = eligible_files.filter(labels__contains=[settings.CORE_REPORT_COMPLETION_LABEL])
            if file_id and eligible_files.exists():
                visible_report = f"report--{file_id}" if job.state == models.JobState.COMPLETED else None
                transaction.on_commit(
                    lambda: schedule_hosted_completion(str(job.pk), visible_report), robust=True,
                )

    if job.state == models.JobState.FAILED and job.type == models.JobType.IMPORT_FILE:
        try:
            if job.file_id:
                with transaction.atomic():
                    job.file.delete()
        except Exception:
            logging.exception("Failed to clean up file for job %s", job_id)


def record_task_failure(args, kwargs, exception):
    from stixify.worker.process_post import ReportStageTimeout

    job_id = args[0] if args else (kwargs or {}).get("job_id")
    if job_id is None:
        return
    try:
        if isinstance(exception, TimeLimitExceeded):
            detail = f" ({exception.args[0]} seconds)" if exception.args else ""
            error = f"Report processing exceeded the worker deadline{detail}. You can retry the report."
            failure = {"code": "worker_deadline_exceeded"}
        elif isinstance(exception, ReportStageTimeout):
            error = str(exception)
            failure = {"code": "stage_deadline_exceeded", "stage": exception.stage}
        elif isinstance(exception, WorkerLostError):
            error = "The worker stopped before the report finished. You can retry the report."
            failure = {"code": "worker_lost"}
        elif isinstance(exception, OperationalError):
            error = QUEUE_UNAVAILABLE_ERROR
            failure = {"code": "job_queue_unavailable"}
        else:
            error = f"task failed: {str(exception) or type(exception).__name__}"
            failure = {"code": "task_failed"}
        finish_job(job_id, error, failure=failure)
    except Job.DoesNotExist:
        logging.warning("Job %s no longer exists", job_id)
    except Exception:
        logging.exception("Failed to record failure for job %s", job_id)


class JobRequest(Request):
    """Record failures that kill a prefork child before its task hooks run."""

    def on_failure(self, exc_info, send_failed_event=True, return_ok=False):
        try:
            return super().on_failure(exc_info, send_failed_event, return_ok)
        finally:
            exception = exc_info.exception
            if isinstance(exception, ExceptionWithTraceback):
                exception = exception.exc
            if isinstance(exception, (WorkerLostError, TimeLimitExceeded)):
                record_task_failure(self.args, self.kwargs, exception)

    def on_timeout(self, soft, timeout):
        try:
            return super().on_timeout(soft, timeout)
        finally:
            if not soft:
                record_task_failure(self.args, self.kwargs, TimeLimitExceeded(timeout))


class JobTask(Task):
    Request = JobRequest

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        record_task_failure(args, kwargs, exc)


def new_task(job: Job):
    extra = job.extra or {}
    file_ids = extra.get("file_ids") if job.type == models.JobType.REPROCESS_FILES else None
    limit = settings.REPORT_IMPORT_TASK_TIMEOUT_SECONDS
    deadline = {"soft_time_limit": limit, "time_limit": limit + settings.REPORT_TASK_TIMEOUT_GRACE_SECONDS}
    if file_ids:
        steps = [process_post.si(job.id, file_id) for file_id in file_ids]
        if extra.get("withdrawal_operation_id") and limit:
            for step in steps:
                step.set(**deadline)
        if settings.BULK_REPROCESS_QUEUE and len(file_ids) > 1:
            for step in steps:
                step.set(queue=settings.BULK_REPROCESS_QUEUE)
        replay_ids = {str(pk) for pk in models.File.objects.filter(
            pk__in=file_ids, obstracts_post_id__isnull=False,
        ).values_list("pk", flat=True)}
        for file_id, step in zip(file_ids, steps):
            if str(file_id) in replay_ids:
                if not settings.OBSTRACTS_IMPORT_QUEUE:
                    raise RuntimeError("Obstracts worker queue is disabled")
                step.set(queue=settings.OBSTRACTS_IMPORT_QUEUE)
        task = chain(*steps)
    else:
        task = process_post.si(job.id)
        if job.file_id and job.file.obstracts_post_id:
            if not settings.OBSTRACTS_IMPORT_QUEUE:
                raise RuntimeError("Obstracts worker queue is disabled")
            task.set(queue=settings.OBSTRACTS_IMPORT_QUEUE)
        if job.type == models.JobType.IMPORT_FILE and limit:
            task.set(**deadline)
    try:
        task.apply_async(
            countdown=POLL_INTERVAL, root_id=str(job.id), task_id=str(job.id),
        )
    except Exception as exc:
        record_task_failure((job.id,), {}, exc)
        raise

def create_reprocessing_job(file_ids, options: dict = None, *, dispatch=True):
    file_ids = [str(file_id) for file_id in file_ids]
    options = dict(options or {})
    options.update(
        file_ids=file_ids,
        progress=dict(
            total_items=len(file_ids),
            processed_items=0,
            failed_processes=0,
            unprocessed_items=len(file_ids),
            current_file_id=None,
            current_index=None,
            stopped_early=False,
            stop_reason=None,
            errors=[],
        ),
    )
    job = models.Job.objects.create(
        id=uuid.uuid4(),
        type=models.JobType.REPROCESS_FILES,
        file=None,
        state=models.JobState.PENDING,
        extra=options,
    )
    if dispatch:
        new_task(job)
    return job

@shared_task(
    base=JobTask,
    soft_time_limit=settings.REPORT_TASK_TIMEOUT_SECONDS or None,
    time_limit=(
        settings.REPORT_TASK_TIMEOUT_SECONDS + settings.REPORT_TASK_TIMEOUT_GRACE_SECONDS
        if settings.REPORT_TASK_TIMEOUT_SECONDS else None
    ),
)
def process_post(job_id, file_id=None, *args):
    from stixify.worker.process_post import process_post_impl

    return process_post_impl(job_id, file_id, *args)


@shared_task(base=JobTask)
def job_completed_with_error(job_id):
    finish_job(job_id)


@signals.task_internal_error.connect
def job_task_internal_error(sender, args=None, kwargs=None, exception=None, **extra):
    # This includes broker failures when Celery publishes the next file in a chain.
    if isinstance(sender, JobTask):
        record_task_failure(args, kwargs, exception)


@signals.worker_ready.connect
def refresh_statistics_when_program_starts(**kwargs):
    auto_refresh_statistics_data.delay()

@shared_task
def update_knowledgebase(job_id):
    job = models.Job.objects.get(pk=job_id)
    try:
        helpers.run_on_collections(job, job.extra["knowledgebase"])
    except Exception as e:
        job.error = str(e)
    job.save(update_fields=["error"])


@shared_task
def reconcile_provisional_cves():
    from stixify.worker.cve_reconciliation import reconcile_cves

    return reconcile_cves()


@shared_task
def auto_refresh_statistics_data():
    build_data_and_add_to_cache(timezone.now())


@shared_task
def sweep_reprocess_checkpoints():
    from stixify.worker.reprocess_checkpoint import delete_expired_checkpoints

    delete_expired_checkpoints()


def _report_import_queue_cutoff(now):
    seconds = settings.REPORT_IMPORT_QUEUE_TIMEOUT_SECONDS
    return now - timedelta(seconds=seconds) if seconds else None


def _expire_pending_import(job_id):
    finish_job(
        job_id, QUEUE_TIMEOUT_ERROR,
        failure={"code": "queue_deadline_exceeded"}, pending_only=True,
    )


def claim_report_import(job, worker_started):
    cutoff = _report_import_queue_cutoff(worker_started)
    if cutoff is not None and job.run_datetime <= cutoff:
        _expire_pending_import(job.pk)
        return False
    return _claim_pending_report_job(job, worker_started)


def _claim_pending_report_job(job, worker_started):
    extra = dict(job.extra or {})
    extra.setdefault("worker_started_at", worker_started.isoformat())
    if not Job.objects.filter(pk=job.pk, state=models.JobState.PENDING).update(
        state=models.JobState.PROCESSING, extra=extra,
    ):
        return False
    job.state = models.JobState.PROCESSING
    job.extra = extra
    return True


def _withdrawal_queue_cutoff(now):
    seconds = settings.REPORT_IMPORT_QUEUE_TIMEOUT_SECONDS or DEFAULT_WITHDRAWAL_QUEUE_TIMEOUT_SECONDS
    return now - timedelta(seconds=seconds)


def _expire_pending_withdrawal(job_id):
    finish_job(
        job_id, WITHDRAWAL_QUEUE_TIMEOUT_ERROR,
        failure={"code": "withdrawal_queue_deadline_exceeded"}, pending_only=True,
    )


def claim_withdrawal_rebuild(job, worker_started):
    if job.run_datetime <= _withdrawal_queue_cutoff(worker_started):
        _expire_pending_withdrawal(job.pk)
        return False
    return _claim_pending_report_job(job, worker_started)


@shared_task
def expire_pending_withdrawal_rebuilds():
    expired = models.ReportWithdrawal.objects.filter(
        phase=models.ReportWithdrawal.Phase.REBUILDING,
        rebuild_job__state=models.JobState.PENDING,
        rebuild_job__run_datetime__lte=_withdrawal_queue_cutoff(timezone.now()),
    ).order_by("rebuild_job__run_datetime").values_list("rebuild_job_id", flat=True)[:100]
    for job_id in list(expired):
        try:
            _expire_pending_withdrawal(job_id)
        except Job.DoesNotExist:
            continue


@shared_task
def expire_pending_report_imports():
    cutoff = _report_import_queue_cutoff(timezone.now())
    if cutoff is None:
        return
    expired = Job.objects.filter(
        type=models.JobType.IMPORT_FILE, state=models.JobState.PENDING, run_datetime__lte=cutoff,
    ).order_by("run_datetime").values_list("pk", flat=True)[:100]
    for job_id in list(expired):
        try:
            _expire_pending_import(job_id)
        except Job.DoesNotExist:
            continue


@shared_task
def sweep_obstracts_uploads():
    from stixify.web.obstracts import discard_upload

    expired = models.ObstractsUpload.objects.filter(
        created__lt=timezone.now() - timedelta(hours=1),
    ).order_by("created").values_list("pk", flat=True)[:100]
    for pk in list(expired):
        discard_upload(pk)
