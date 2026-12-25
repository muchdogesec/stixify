"""Persist evidence from a trusted in-process retirement verifier.

No HTTP view or management command accepts these observations. The provider
verifier that would produce them in production has not been implemented.
"""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from stixify.web.models import ReportWithdrawal
from stixify.web.withdrawals import WithdrawalConflict, _verified_red_graph, lock_withdrawal_scope


@dataclass(frozen=True)
class RetirementObservation:
    operation_id: UUID
    file_id: UUID
    identity_id: str
    original_sha256: str
    rebuild_job_id: UUID
    manifest_sha256: str
    provider_epoch_sha256: str
    provider_route_evidence_sha256: str
    legacy_inventory_sha256: str
    owner_access_evidence_sha256: str
    verifier_revision: str
    preflight_at: datetime
    writer_cutoff_at: datetime
    verified_at: datetime


def canonical_digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _validate(observation):
    if type(observation) is not RetirementObservation:
        raise WithdrawalConflict("An internal retirement observation is required")
    if not all(isinstance(value, UUID) for value in (
        observation.operation_id, observation.file_id, observation.rebuild_job_id,
    )):
        raise WithdrawalConflict("Invalid retirement scope")
    for value in (
        observation.original_sha256, observation.manifest_sha256, observation.provider_epoch_sha256,
        observation.provider_route_evidence_sha256, observation.legacy_inventory_sha256,
        observation.owner_access_evidence_sha256,
    ):
        if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
            raise WithdrawalConflict("Invalid retirement evidence digest")
    if type(observation.verifier_revision) is not str or not re.fullmatch(r"[0-9a-f]{40}", observation.verifier_revision):
        raise WithdrawalConflict("Invalid retirement verifier revision")
    times = (observation.preflight_at, observation.writer_cutoff_at, observation.verified_at)
    if not all(isinstance(value, datetime) and timezone.is_aware(value) for value in times):
        raise WithdrawalConflict("Retirement evidence must use timezone-aware timestamps")
    if not max(times[:2]) <= times[2] <= timezone.now():
        raise WithdrawalConflict("Invalid retirement observation interval")


@transaction.atomic
def _record_retirement_observation(observation):
    """Bind one immutable observation without transitioning the withdrawal."""
    _validate(observation)
    operation, file = lock_withdrawal_scope(
        observation.operation_id, observation.file_id,
        identity_id=observation.identity_id, original_sha256=observation.original_sha256,
    )
    manifest = operation.replacement_manifest
    scope = {
        "scope": "staged_core_replacements_only",
        "operation_id": str(operation.pk),
        "file_id": str(file.pk),
        "report_id": file.report_id,
        "identity_id": operation.identity_id,
        "original_sha256": operation.original_sha256,
        "rebuild_job_id": str(observation.rebuild_job_id),
    }
    if (
        operation.phase != ReportWithdrawal.Phase.REBUILDING
        or operation.completed_at is not None
        or operation.rebuild_job_id != observation.rebuild_job_id
        or operation.created_at > observation.verified_at
        or not isinstance(manifest, dict)
        or not manifest.get("assets")
        or any(manifest.get(key) != value for key, value in scope.items())
        or canonical_digest(manifest) != observation.manifest_sha256
        or not _verified_red_graph(operation, file)
    ):
        raise WithdrawalConflict("Retirement evidence does not match the quarantined generation")
    payload = {
        "protocol": "provider-retirement-v1",
        "operation_id": str(operation.pk),
        "publication_generation": str(operation.pk),
        "file_id": str(file.pk),
        "report_id": file.report_id,
        "identity_id": operation.identity_id,
        "original_sha256": operation.original_sha256,
        "rebuild_job_id": str(operation.rebuild_job_id),
        "manifest_sha256": observation.manifest_sha256,
        "provider_epoch_sha256": observation.provider_epoch_sha256,
        "provider_route_evidence_sha256": observation.provider_route_evidence_sha256,
        "legacy_inventory_sha256": observation.legacy_inventory_sha256,
        "owner_access_evidence_sha256": observation.owner_access_evidence_sha256,
        "verifier_revision": observation.verifier_revision,
        "preflight_at": observation.preflight_at.astimezone(UTC).isoformat(),
        "writer_cutoff_at": observation.writer_cutoff_at.astimezone(UTC).isoformat(),
        "verified_at": observation.verified_at.astimezone(UTC).isoformat(),
    }
    digest = canonical_digest(payload)
    receipt = {**payload, "sha256": digest}
    if operation.retirement_receipt is None:
        operation.retirement_receipt = receipt
        operation.save(update_fields=["retirement_receipt"])
    elif operation.retirement_receipt != receipt:
        raise WithdrawalConflict("Retirement evidence differs from the recorded receipt")
    return digest
