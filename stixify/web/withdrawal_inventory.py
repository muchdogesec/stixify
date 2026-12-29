"""Verify the current Core storage namespace for a quarantined direct import.

This local-only check does not establish historical bucket or alias coverage and
is not authority to retire assets or lift quarantine.
"""

from hashlib import sha256
from pathlib import PurePosixPath

from django.db import transaction
from django.db.models import Q
from storages.backends.s3 import S3Storage

from stixify.web.models import File, FileImage, Job, JobState, JobType, ReportWithdrawal, upload_to_func
from stixify.web.withdrawals import WithdrawalConflict, lock_withdrawal_scope


MAX_ASSETS = 256
MAX_BYTES = 128 * 1024 * 1024


@transaction.atomic
def verify_core_storage_snapshot(operation_id, file_id, *, identity_id, original_sha256):
    operation, file = lock_withdrawal_scope(
        operation_id, file_id, identity_id=identity_id, original_sha256=original_sha256,
    )
    if operation.phase == ReportWithdrawal.Phase.COMPLETED or file.obstracts_post_id:
        raise WithdrawalConflict("A quarantined direct import is required")
    jobs = Job.objects.filter(
        Q(file=file) | Q(type=JobType.REPROCESS_FILES, extra__file_ids__contains=[str(file.pk)]),
    )
    if jobs.filter(state__in=(JobState.PENDING, JobState.PROCESSING)).exists():
        raise WithdrawalConflict("The report still has an active Core job")

    fields = [("original", file.file), ("markdown", file.markdown_file)]
    if file.pdf_file:
        fields.append(("pdf", file.pdf_file))
    fields.extend(("image", image.file) for image in file.images.order_by("pk")[:MAX_ASSETS])
    if len(fields) > MAX_ASSETS:
        raise WithdrawalConflict("The current inventory exceeds its asset limit")

    storage = file.file.storage
    if isinstance(storage, S3Storage) and storage.location.strip("/") != "files":
        raise WithdrawalConflict("Core storage uses an unsupported object namespace")
    scope = PurePosixPath(upload_to_func(file, ""))
    expected = {}
    for role, field in fields:
        key = PurePosixPath(field.name or "")
        if (
            field.storage is not storage or key.parent != scope.parent
            or not key.name.startswith(scope.name) or key.name == scope.name
            or field.name != str(key) or field.name in expected
        ):
            raise WithdrawalConflict("The current inventory has an unsupported or missing asset")
        expected[field.name] = role

    if File.objects.exclude(pk=file.pk).filter(
        Q(file__in=expected) | Q(markdown_file__in=expected) | Q(pdf_file__in=expected),
    ).exists() or FileImage.objects.exclude(report=file).filter(file__in=expected).exists():
        raise WithdrawalConflict("The current inventory has an unrelated Core reference")

    try:
        directories, names = storage.listdir(str(scope.parent))
        if directories or len(names) != len(expected) or set(names) != {PurePosixPath(key).name for key in expected}:
            raise WithdrawalConflict("Current storage does not match the Core asset references")
        assets = []
        remaining = MAX_BYTES
        for key, role in sorted(expected.items()):
            digest = sha256()
            size = 0
            with storage.open(key, "rb") as obj:
                for block in iter(lambda: obj.read(1024 * 1024), b""):
                    remaining -= len(block)
                    if remaining < 0:
                        raise WithdrawalConflict("The current inventory exceeds its byte limit")
                    size += len(block)
                    digest.update(block)
            if not size:
                raise WithdrawalConflict("The current inventory contains an empty asset")
            # Core production S3Storage uses location="files". Use the
            # same canonical namespace for synthetic filesystem checks.
            key_digest = sha256(f"files/{key}".encode()).hexdigest()
            assets.append({
                "key_sha256": key_digest, "role": role, "size": size, "sha256": digest.hexdigest(),
            })
    except WithdrawalConflict:
        raise
    except Exception:
        raise WithdrawalConflict("Could not verify current Core storage") from None

    if next(asset["sha256"] for asset in assets if asset["role"] == "original") != original_sha256:
        raise WithdrawalConflict("The original object does not match the withdrawal scope")
    return {
        "operation_id": str(operation.pk), "file_id": str(file.pk), "report_id": file.report_id,
        "identity_id": identity_id, "original_sha256": original_sha256,
        "scope": "current_core_storage_only", "assets": assets,
        "pdf_served_from_original": bool(file.archived_pdf and file.archived_pdf.name == file.file.name),
    }
