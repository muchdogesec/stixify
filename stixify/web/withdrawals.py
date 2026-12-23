"""Internal, one-way withdrawal primitives for a published imported report."""
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from stixify.web.models import File, Job, JobState, JobType, ReportWithdrawal, TLP_Levels


class WithdrawalConflict(ValueError):
    pass


@transaction.atomic
def begin_report_withdrawal(operation_id, file_id, *, identity_id, original_sha256):
    operation_id = UUID(str(operation_id))
    file_id = UUID(str(file_id))
    file = File.objects.select_for_update().get(pk=file_id)
    if file.identity_id != identity_id or not file.original_sha256 or file.original_sha256 != original_sha256:
        raise WithdrawalConflict("The file does not match the approved withdrawal scope")

    operation = ReportWithdrawal.objects.filter(file=file).first()
    if operation:
        if (
            operation.pk != operation_id
            or operation.identity_id != identity_id
            or operation.original_sha256 != original_sha256
            or file.tlp_level != TLP_Levels.RED
        ):
            raise WithdrawalConflict("The file already has a different or inconsistent withdrawal")
        return operation

    if file.tlp_level not in (TLP_Levels.CLEAR, TLP_Levels.GREEN) or not Job.objects.filter(
        file=file, type=JobType.IMPORT_FILE, state=JobState.COMPLETED,
    ).exists():
        raise WithdrawalConflict("Withdrawal requires a completed public file import")
    operation = ReportWithdrawal.objects.create(
        pk=operation_id, file=file, identity_id=identity_id, original_sha256=original_sha256,
    )
    file.tlp_level = TLP_Levels.RED
    file.save(update_fields=["tlp_level", "updated"])
    return operation


def lock_file_for_report_mutation(file_id, *, missing_ok=False):
    """Call in the mutation transaction, after the normal endpoint lookup."""
    from rest_framework.exceptions import NotFound

    file = File.objects.select_for_update().filter(pk=file_id).first()
    if file is None:
        if missing_ok:
            return None
        raise NotFound()
    if ReportWithdrawal.objects.filter(file_id=file.pk).exclude(
        phase=ReportWithdrawal.Phase.COMPLETED,
    ).exists():
        raise NotFound()
    return file


def require_current_report_publication(locked_file, processed_file, job):
    """Call under the File lock immediately before graph and metadata publication."""
    if locked_file.tlp_level != processed_file.tlp_level:
        raise WithdrawalConflict("The file marking changed during processing")
    require_current_rebuild_job(locked_file, job)


def require_current_rebuild_job(file, job):
    operation = ReportWithdrawal.objects.filter(file=file).first()
    if operation is None:
        return
    if (
        operation.phase == ReportWithdrawal.Phase.COMPLETED
        and operation.completed_at is not None
        and job.run_datetime > operation.completed_at
        and job.type == JobType.REPROCESS_FILES
        and not (job.extra or {}).get("withdrawal_operation_id")
        and file.tlp_level == TLP_Levels.RED
        and file.identity_id == operation.identity_id
        and file.original_sha256 == operation.original_sha256
    ):
        return
    if (
        operation.phase != ReportWithdrawal.Phase.REBUILDING
        or operation.rebuild_job_id != job.pk
        or job.type != JobType.REPROCESS_FILES
        or file.tlp_level != TLP_Levels.RED
        or operation.identity_id != file.identity_id
        or operation.original_sha256 != file.original_sha256
    ):
        raise WithdrawalConflict("Only the current RED withdrawal rebuild may publish this file")


@transaction.atomic
def remove_report_withdrawal_graph(operation_id):
    """Remove the old graph; retain quarantine if either backing removal or verification fails."""
    file_id = ReportWithdrawal.objects.values_list("file_id", flat=True).get(pk=operation_id)
    file = File.objects.select_for_update().get(pk=file_id)
    operation = ReportWithdrawal.objects.get(pk=operation_id)
    if (
        file.tlp_level != TLP_Levels.RED
        or file.identity_id != operation.identity_id
        or file.original_sha256 != operation.original_sha256
    ):
        raise WithdrawalConflict("The file no longer matches its withdrawal scope")
    if operation.phase == ReportWithdrawal.Phase.REBUILDING:
        if operation.rebuild_job and operation.rebuild_job.state not in (JobState.FAILED, JobState.CANCELED):
            raise WithdrawalConflict("The current rebuild has not failed")
    elif operation.phase != ReportWithdrawal.Phase.QUARANTINED:
        return operation

    from stixify.web.views import ReportView

    ReportView.remove_report(file.report_id, imported=True)
    if ReportView.withdrawal_graph_exists(file.report_id):
        raise WithdrawalConflict("The withdrawn graph is still visible")
    operation.phase = ReportWithdrawal.Phase.GRAPH_REMOVED
    operation.rebuild_job = None
    operation.save(update_fields=["phase", "rebuild_job"])
    return operation


def quarantined_file_ids():
    return ReportWithdrawal.objects.exclude(
        phase=ReportWithdrawal.Phase.COMPLETED,
    ).values_list("file_id", flat=True)


def quarantined_report_ids():
    return [f"report--{file_id}" for file_id in quarantined_file_ids()]


def restricted_graph_report_ids(visible_to):
    if not visible_to:
        return quarantined_report_ids()
    # Some SCOs lack a created_by_ref. Enforce completed RED visibility on
    # report provenance as well as the individual STIX document fields.
    ids = ReportWithdrawal.objects.exclude(
        phase=ReportWithdrawal.Phase.COMPLETED, identity_id=visible_to,
    ).values_list("file_id", flat=True)
    return [f"report--{file_id}" for file_id in ids]


def public_historical_report_ids(candidates):
    # Legacy Core does not authenticate the identity claimed by visible_to.
    # Historical fallback therefore needs a completed, presently public file.
    from django.db.models import Exists, OuterRef

    file_ids = []
    for report_id in candidates:
        if isinstance(report_id, str) and report_id.startswith("report--"):
            try:
                file_ids.append(UUID(report_id.removeprefix("report--")))
            except ValueError:
                continue
    completed = Job.objects.filter(
        file_id=OuterRef("pk"), type=JobType.IMPORT_FILE, state=JobState.COMPLETED,
    )
    ids = File.objects.filter(
        Exists(completed), pk__in=file_ids, tlp_level__in=(TLP_Levels.CLEAR, TLP_Levels.GREEN),
    ).exclude(pk__in=quarantined_file_ids()).values_list("pk", flat=True)
    return [f"report--{file_id}" for file_id in ids]


@transaction.atomic
def start_report_withdrawal_rebuild(operation_id):
    from stixify.worker.tasks import create_reprocessing_job, new_task

    file_id = ReportWithdrawal.objects.values_list("file_id", flat=True).get(pk=operation_id)
    file = File.objects.select_for_update().get(pk=file_id)
    operation = ReportWithdrawal.objects.select_related("rebuild_job").get(pk=operation_id)
    if (
        file.tlp_level != TLP_Levels.RED
        or file.identity_id != operation.identity_id
        or file.original_sha256 != operation.original_sha256
    ):
        raise WithdrawalConflict("The file no longer matches its withdrawal scope")
    if operation.phase in (ReportWithdrawal.Phase.REBUILDING, ReportWithdrawal.Phase.COMPLETED):
        return operation.rebuild_job
    if operation.phase != ReportWithdrawal.Phase.GRAPH_REMOVED or not file.txt2stix_data:
        raise WithdrawalConflict("Rebuild requires verified graph removal and saved extraction")
    job = create_reprocessing_job(
        [file.pk], {"skip_extraction": True, "withdrawal_operation_id": str(operation.pk)}, dispatch=False,
    )
    operation.phase = ReportWithdrawal.Phase.REBUILDING
    operation.rebuild_job = job
    operation.save(update_fields=["phase", "rebuild_job"])
    transaction.on_commit(lambda: new_task(job), robust=True)
    return job


def _verified_red_graph(operation, file):
    from stixify.web.views import ReportView

    job = operation.rebuild_job
    return (
        operation.phase in (ReportWithdrawal.Phase.REBUILDING, ReportWithdrawal.Phase.COMPLETED)
        and job is not None
        and job.type == JobType.REPROCESS_FILES
        and job.state == JobState.COMPLETED
        and (job.extra or {}).get("withdrawal_operation_id") == str(operation.pk)
        and (job.extra or {}).get("file_ids") == [str(file.pk)]
        and file.tlp_level == TLP_Levels.RED
        and file.identity_id == operation.identity_id
        and file.original_sha256 == operation.original_sha256
        and ReportView.withdrawal_graph_is_red(file.report_id, file.identity_id)
    )


def lock_withdrawal_scope(operation_id, file_id, *, identity_id, original_sha256):
    file = File.objects.select_for_update().filter(
        pk=file_id, identity_id=identity_id, original_sha256=original_sha256, tlp_level=TLP_Levels.RED,
    ).first()
    if file is None:
        raise WithdrawalConflict("No withdrawal matched the approved scope")
    operation = ReportWithdrawal.objects.select_related("rebuild_job").filter(
        pk=operation_id, file=file, identity_id=identity_id, original_sha256=original_sha256,
    ).first()
    if operation is None:
        raise WithdrawalConflict("No withdrawal matched the approved scope")
    return operation, file


@transaction.atomic
def read_report_withdrawal(operation_id, file_id, *, identity_id, original_sha256, expected_job_id=None):
    operation, file = lock_withdrawal_scope(
        operation_id, file_id, identity_id=identity_id, original_sha256=original_sha256,
    )
    if expected_job_id is not None and operation.rebuild_job_id != expected_job_id:
        raise WithdrawalConflict("No withdrawal matched the approved scope")
    job = operation.rebuild_job
    return {
        "operation_id": str(operation.pk), "file_id": str(file.pk), "report_id": file.report_id,
        "identity_id": file.identity_id, "original_sha256": file.original_sha256,
        "rebuild_job_id": str(job.pk) if job else None, "rebuild_job_state": job.state if job else None,
        "phase": operation.phase, "tlp_level": file.tlp_level,
        "graph_verified": _verified_red_graph(operation, file),
    }


@transaction.atomic
def complete_report_withdrawal(operation_id):
    file_id = ReportWithdrawal.objects.values_list("file_id", flat=True).get(pk=operation_id)
    file = File.objects.select_for_update().get(pk=file_id)
    operation = ReportWithdrawal.objects.select_related("rebuild_job").get(pk=operation_id)
    job = operation.rebuild_job
    if not _verified_red_graph(operation, file):
        raise WithdrawalConflict("The dedicated rebuild has not produced a verified RED graph")
    if operation.phase != ReportWithdrawal.Phase.COMPLETED:
        operation.phase = ReportWithdrawal.Phase.COMPLETED
        operation.completed_at = timezone.now()
        operation.save(update_fields=["phase", "completed_at"])
    return {
        "operation_id": str(operation.pk), "file_id": str(file.pk), "report_id": file.report_id,
        "identity_id": file.identity_id, "original_sha256": file.original_sha256,
        "rebuild_job_id": str(job.pk), "phase": operation.phase, "tlp_level": file.tlp_level,
    }
