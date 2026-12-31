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
from django.utils.dateparse import parse_datetime

from stixify.web.models import ReportWithdrawal
from stixify.web.withdrawals import WithdrawalConflict, _verified_red_graph, lock_withdrawal_scope


@dataclass(frozen=True)
class ApprovedRetirementFixture:
    """Exact pin loaded by a protected producer from its own fixture registry."""

    operation_id: UUID
    file_id: UUID
    identity_id: str
    original_sha256: str
    rebuild_job_id: UUID
    manifest_sha256: str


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
    hosted_inventory_sha256: str
    hosted_alias_coverage_sha256: str
    owner_access_evidence_sha256: str
    verifier_revision: str
    preflight_at: datetime
    writer_cutoff_at: datetime
    verified_at: datetime


def canonical_digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _staged_manifest_matches(manifest, scope, manifest_sha256):
    return (
        isinstance(manifest, dict)
        and bool(manifest.get("assets"))
        and all(manifest.get(key) == value for key, value in scope.items())
        and canonical_digest(manifest) == manifest_sha256
    )


@transaction.atomic
def _resolve_retirement_producer_scope(fixture):
    """Read a trusted fixture pin under the Core locks before any provider observation.

    This is an in-process check only. The producer owns approval and obtains
    the fixture from its protected registry. The read confers no receipt authority.
    """
    _, scope = _lock_retirement_producer_scope(fixture)
    return scope


def _lock_retirement_producer_scope(fixture):
    from stixify.web.models import Job

    if type(fixture) is not ApprovedRetirementFixture:
        raise WithdrawalConflict("An approved internal retirement fixture is required")
    try:
        team_id = UUID(fixture.identity_id.removeprefix("identity--"))
    except (AttributeError, TypeError, ValueError):
        raise WithdrawalConflict("Invalid retirement fixture scope") from None
    if (
        not team_id.int or fixture.identity_id != f"identity--{team_id}"
        or not all(isinstance(value, UUID) and value.int for value in (
            fixture.operation_id, fixture.file_id, fixture.rebuild_job_id,
        ))
        or not all(type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value) for value in (
            fixture.original_sha256, fixture.manifest_sha256,
        ))
    ):
        raise WithdrawalConflict("Invalid retirement fixture scope")

    operation, file = lock_withdrawal_scope(
        fixture.operation_id, fixture.file_id,
        identity_id=fixture.identity_id, original_sha256=fixture.original_sha256,
    )
    operation = ReportWithdrawal.objects.select_for_update().get(pk=operation.pk)
    scope = {
        "operation_id": str(operation.pk),
        "file_id": str(file.pk),
        "report_id": file.report_id,
        "identity_id": operation.identity_id,
        "original_sha256": operation.original_sha256,
        "rebuild_job_id": str(fixture.rebuild_job_id),
    }
    manifest_scope = {"scope": "staged_core_replacements_only", **scope}
    if (
        operation.phase != ReportWithdrawal.Phase.REBUILDING
        or operation.completed_at is not None
        or file.obstracts_post_id is not None
        or operation.rebuild_job_id != fixture.rebuild_job_id
        or not _staged_manifest_matches(operation.replacement_manifest, manifest_scope, fixture.manifest_sha256)
    ):
        raise WithdrawalConflict("Retirement fixture does not match the quarantined generation")

    operation.rebuild_job = Job.objects.select_for_update().filter(pk=fixture.rebuild_job_id).first()
    if not _verified_red_graph(operation, file):
        raise WithdrawalConflict("A verified RED rebuild is required for the retirement fixture")
    return operation, {
        **scope,
        "publication_generation": str(operation.pk),
        "team_id": str(team_id),
        "core_manifest_sha256": fixture.manifest_sha256,
    }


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
        observation.hosted_inventory_sha256, observation.hosted_alias_coverage_sha256,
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
        or not _staged_manifest_matches(manifest, scope, observation.manifest_sha256)
        or not _verified_red_graph(operation, file)
    ):
        raise WithdrawalConflict("Retirement evidence does not match the quarantined generation")
    receipt = _canonical_retirement_receipt(operation, file.report_id, observation)
    if operation.retirement_receipt is None:
        operation.retirement_receipt = receipt
        operation.save(update_fields=["retirement_receipt"])
    elif operation.retirement_receipt != receipt:
        raise WithdrawalConflict("Retirement evidence differs from the recorded receipt")
    return receipt["sha256"]


@transaction.atomic
def _build_retirement_receipt(observation, *, fixture):
    """Compute the candidate receipt using the approved held Core scope.

    The returned receipt is a candidate for independent attestation. This
    read-only helper does not persist observations or establish authority.
    """
    _validate(observation)
    if type(fixture) is not ApprovedRetirementFixture:
        raise WithdrawalConflict("An approved internal retirement fixture is required")
    if (
        observation.operation_id != fixture.operation_id
        or observation.file_id != fixture.file_id
        or observation.identity_id != fixture.identity_id
        or observation.rebuild_job_id != fixture.rebuild_job_id
        or observation.original_sha256 != fixture.original_sha256
        or observation.manifest_sha256 != fixture.manifest_sha256
    ):
        raise WithdrawalConflict("Retirement evidence does not match the approved fixture")
    operation, scope = _lock_retirement_producer_scope(fixture)
    if operation.created_at > observation.verified_at:
        raise WithdrawalConflict("Retirement evidence predates the approved fixture")
    receipt = _canonical_retirement_receipt(operation, scope["report_id"], observation)
    if operation.retirement_receipt is not None and operation.retirement_receipt != receipt:
        raise WithdrawalConflict("Retirement evidence differs from the recorded receipt")
    return receipt


def _canonical_retirement_receipt(operation, report_id, observation):
    payload = {
        "protocol": "provider-retirement-v1",
        "operation_id": str(operation.pk),
        "publication_generation": str(operation.pk),
        "file_id": str(operation.file_id),
        "report_id": report_id,
        "identity_id": operation.identity_id,
        "original_sha256": operation.original_sha256,
        "rebuild_job_id": str(operation.rebuild_job_id),
        "manifest_sha256": observation.manifest_sha256,
        "provider_epoch_sha256": observation.provider_epoch_sha256,
        "provider_route_evidence_sha256": observation.provider_route_evidence_sha256,
        "legacy_inventory_sha256": observation.legacy_inventory_sha256,
        "hosted_inventory_sha256": observation.hosted_inventory_sha256,
        "hosted_alias_coverage_sha256": observation.hosted_alias_coverage_sha256,
        "owner_access_evidence_sha256": observation.owner_access_evidence_sha256,
        "verifier_revision": observation.verifier_revision,
        "preflight_at": observation.preflight_at.astimezone(UTC).isoformat(),
        "writer_cutoff_at": observation.writer_cutoff_at.astimezone(UTC).isoformat(),
        "verified_at": observation.verified_at.astimezone(UTC).isoformat(),
    }
    return {**payload, "sha256": canonical_digest(payload)}


def _provider_observation_is_authoritative(operation, receipt):
    """Require independently authenticated provider provenance before production use."""
    return False


def _check_replacement_storage(operation, file, manifest):
    from stixify.web.withdrawal_replacement import (
        _destination_proof, private_withdrawal_storage, withdrawal_replacement_key, withdrawal_storage_digest,
    )

    try:
        storage = private_withdrawal_storage(file)
        if withdrawal_storage_digest(storage) != manifest["destination_sha256"]:
            raise WithdrawalConflict("The retirement storage binding changed")
        client = storage.connection.meta.client
        pdf_role = "original" if manifest["pdf_served_from_original"] else "pdf"
        for asset in manifest["assets"]:
            key = withdrawal_replacement_key(storage, operation.pk, asset)
            if sha256(key.encode()).hexdigest() != asset["replacement_key_sha256"]:
                raise WithdrawalConflict("The retirement asset binding changed")
            bind_pdf = asset["role"] == pdf_role
            proof = _destination_proof(client, storage.bucket_name, key, asset, bind_pdf=bind_pdf)
            if proof is None or (bind_pdf and proof != manifest["pdf_object"]):
                raise WithdrawalConflict("A staged retirement asset is unavailable or changed")
    except WithdrawalConflict:
        raise
    except Exception:
        raise WithdrawalConflict("Could not verify the staged retirement assets") from None


def _bound_authoritative_receipt(operation, file, rebuild_job_id, receipt_sha256):
    receipt = operation.retirement_receipt
    manifest = operation.replacement_manifest
    scope = {
        "operation_id": str(operation.pk),
        "file_id": str(file.pk),
        "report_id": file.report_id,
        "identity_id": file.identity_id,
        "original_sha256": file.original_sha256,
        "rebuild_job_id": str(rebuild_job_id),
    }
    if (
        not isinstance(rebuild_job_id, UUID)
        or operation.rebuild_job_id != rebuild_job_id
        or not isinstance(receipt, dict)
        or not isinstance(manifest, dict)
        or not manifest.get("assets")
        or manifest.get("scope") != "staged_core_replacements_only"
        or any(receipt.get(key) != value or manifest.get(key) != value for key, value in scope.items())
        or receipt.get("publication_generation") != str(operation.pk)
        or receipt.get("protocol") != "provider-retirement-v1"
        or receipt.get("sha256") != receipt_sha256
        or canonical_digest({key: value for key, value in receipt.items() if key != "sha256"}) != receipt_sha256
        or canonical_digest(manifest) != receipt.get("manifest_sha256")
        or not all(re.fullmatch(r"[0-9a-f]{64}", str(receipt.get(key, ""))) for key in (
            "hosted_inventory_sha256", "hosted_alias_coverage_sha256",
        ))
        or not _provider_observation_is_authoritative(operation, receipt)
    ):
        return None

    try:
        verified_at = parse_datetime(receipt["verified_at"])
    except (KeyError, TypeError, ValueError):
        return None
    if not verified_at or not timezone.is_aware(verified_at) or not operation.created_at <= verified_at <= timezone.now():
        return None
    return receipt


@transaction.atomic
def _finalize_retirement(
    operation_id, file_id, *, identity_id, original_sha256, rebuild_job_id, receipt_sha256,
):
    """Prepare the terminal transition without exposing a production entrypoint."""
    from stixify.web.models import Job

    operation, file = lock_withdrawal_scope(
        operation_id, file_id, identity_id=identity_id, original_sha256=original_sha256,
    )
    operation = ReportWithdrawal.objects.select_for_update().get(pk=operation.pk)
    if _bound_authoritative_receipt(operation, file, rebuild_job_id, receipt_sha256) is None:
        raise WithdrawalConflict("No authoritative retirement receipt matched the scope")
    manifest = operation.replacement_manifest

    completed = operation.phase == ReportWithdrawal.Phase.COMPLETED
    if not completed and operation.phase != ReportWithdrawal.Phase.REBUILDING:
        raise WithdrawalConflict("The withdrawal is not ready for completion")
    if completed != (operation.completed_at is not None):
        raise WithdrawalConflict("The withdrawal completion state is inconsistent")
    operation.rebuild_job = Job.objects.select_for_update().filter(pk=rebuild_job_id).first()
    if not _verified_red_graph(operation, file):
        raise WithdrawalConflict("A verified RED rebuild is required before completion")
    _check_replacement_storage(operation, file, manifest)
    if not completed:
        operation.phase = ReportWithdrawal.Phase.COMPLETED
        operation.completed_at = timezone.now()
        operation.save(update_fields=["phase", "completed_at"])
    return receipt_sha256


def _terminal_status_evidence(operation, file, expected_job_id):
    """Called under the File lock by the authenticated status reader."""
    from stixify.web.models import Job

    if expected_job_id is None or operation.phase != ReportWithdrawal.Phase.COMPLETED:
        return {}
    operation = ReportWithdrawal.objects.select_for_update().get(pk=operation.pk)
    if operation.completed_at is None or operation.phase != ReportWithdrawal.Phase.COMPLETED:
        return {}
    candidate = operation.retirement_receipt
    if not isinstance(candidate, dict):
        return {}
    digest = candidate.get("sha256")
    receipt = _bound_authoritative_receipt(operation, file, expected_job_id, digest)
    if receipt is None:
        return {}
    operation.rebuild_job = Job.objects.select_for_update().filter(pk=expected_job_id).first()
    snapshot = _verified_red_graph(operation, file, snapshot=True)
    if snapshot is None:
        return {}
    return {
        "retirement_receipt_sha256": digest,
        "replacement_manifest_sha256": receipt["manifest_sha256"],
        "hosted_inventory_sha256": receipt["hosted_inventory_sha256"],
        "hosted_alias_coverage_sha256": receipt["hosted_alias_coverage_sha256"],
        "report_snapshot": snapshot,
    }
