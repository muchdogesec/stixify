from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from django.core.files.base import ContentFile

from stixify.web import models
from stixify.web.withdrawal_inventory import verify_core_storage_snapshot
from stixify.web.withdrawals import WithdrawalConflict, begin_report_withdrawal


@pytest.fixture
def archive(stixify_file, settings, tmp_path):
    settings.STORAGES = {
        **settings.STORAGES,
        "default": {
            "BACKEND": "django.core.files.storage.FileSystemStorage",
            "OPTIONS": {"location": tmp_path},
        },
    }
    file = stixify_file
    original = b"exact original bytes"
    file.file.save("original.txt", ContentFile(original), save=False)
    file.markdown_file.save("markdown.md", ContentFile(b"test markdown"), save=False)
    file.pdf_file.save("converted.pdf", ContentFile(b"synthetic PDF"), save=False)
    file.tlp_level = models.TLP_Levels.GREEN
    file.original_sha256 = sha256(original).hexdigest()
    file.save()
    image = models.FileImage(report=file, name="picture.png")
    image.file.save("picture.png", ContentFile(b"synthetic image"))
    models.Job.objects.create(file=file, type=models.JobType.IMPORT_FILE, state=models.JobState.COMPLETED)
    scope = {"identity_id": file.identity_id, "original_sha256": file.original_sha256}
    operation = begin_report_withdrawal(uuid4(), file.pk, **scope)
    return file, operation, scope


@pytest.mark.django_db
def test_storage_snapshot_verifies_and_hashes_exact_current_references(archive):
    file, operation, scope = archive
    original_key = sha256(f"files/{file.file.name}".encode()).hexdigest()
    snapshot = verify_core_storage_snapshot(operation.pk, file.pk, **scope)
    assert snapshot["scope"] == "current_core_storage_only"
    assert {asset["role"] for asset in snapshot["assets"]} == {"original", "markdown", "pdf", "image"}
    assert next(asset for asset in snapshot["assets"] if asset["role"] == "original") == {
        "key_sha256": original_key, "role": "original", "size": len(b"exact original bytes"),
        "sha256": file.original_sha256,
    }
    assert not snapshot["pdf_served_from_original"]
    assert file.file.name not in str(snapshot)
    operation.refresh_from_db()
    assert operation.phase == models.ReportWithdrawal.Phase.QUARANTINED
    assert verify_core_storage_snapshot(operation.pk, file.pk, **scope) == snapshot


@pytest.mark.django_db
@pytest.mark.parametrize("issue", ["active_direct", "active_bulk", "orphan", "missing", "foreign", "shared_reference"])
def test_storage_snapshot_fails_closed_for_incomplete_or_active_inventory(archive, issue):
    file, operation, scope = archive
    storage = file.file.storage
    if issue == "active_direct":
        models.Job.objects.create(file=file, state=models.JobState.PROCESSING)
    elif issue == "active_bulk":
        models.Job.objects.create(
            type=models.JobType.REPROCESS_FILES, state=models.JobState.PENDING,
            extra={"file_ids": [str(file.pk)]},
        )
    elif issue == "orphan":
        storage.save(f"{file.file.name}.orphan", ContentFile(b"unexpected old asset"))
    elif issue == "missing":
        storage.delete(file.markdown_file.name)
    elif issue == "foreign":
        file.markdown_file.name = file.markdown_file.name.replace(str(file.pk), str(uuid4()))
        file.save(update_fields=["markdown_file"])
    elif issue == "shared_reference":
        models.File.objects.create(file=file.file.name, identity=file.identity, profile=file.profile)
    with pytest.raises(WithdrawalConflict):
        verify_core_storage_snapshot(operation.pk, file.pk, **scope)


@pytest.mark.django_db
def test_operator_command_reports_current_scope_without_storage_names(archive):
    import json
    from io import StringIO
    from django.core.management import call_command
    from django.core.management.base import CommandError

    file, operation, scope = archive
    stdout = StringIO()
    call_command(
        "verify_withdrawal_storage_snapshot", str(operation.pk), str(file.pk), stdout=stdout, **scope,
    )
    output = stdout.getvalue()
    snapshot = json.loads(output)
    assert snapshot == verify_core_storage_snapshot(operation.pk, file.pk, **scope)
    assert snapshot["scope"] == "current_core_storage_only"
    assert file.file.name not in output
    assert "://" not in output

    for operation_id, supplied_scope, error in (
        ("invalid", scope, "valid exact withdrawal scope"),
        (str(uuid4()), scope, "No withdrawal matched"),
        (str(operation.pk), {**scope, "original_sha256": "b" * 64}, "No withdrawal matched"),
    ):
        rejected = StringIO()
        with pytest.raises(CommandError, match=error):
            call_command(
                "verify_withdrawal_storage_snapshot", operation_id, str(file.pk),
                stdout=rejected, **supplied_scope,
            )
        assert rejected.getvalue() == ""
    operation.refresh_from_db()
    assert operation.phase == models.ReportWithdrawal.Phase.QUARANTINED
    assert operation.completed_at is None


@pytest.mark.django_db
def test_stage_exact_replacements_across_local_s3_transport(
    archive, settings, client, cleanup_report_graph, monkeypatch,
):
    import os
    from arango import ArangoClient
    from django.core.files.storage import storages
    from stixify.web.withdrawal_replacement import stage_withdrawal_replacements
    from stixify.web.withdrawals import complete_report_withdrawal

    endpoint = os.environ.get("STIXIFY_FIXTURE_S3_URL")
    if not endpoint:
        pytest.skip("requires the isolated S3 fixture endpoint")

    file, operation, scope = archive
    with pytest.raises(WithdrawalConflict, match="storage is unavailable"):
        stage_withdrawal_replacements(operation.pk, file.pk, **scope)
    bucket = f"private-withdrawal-{uuid4().hex}"
    settings.STORAGES = {
        **settings.STORAGES,
        "withdrawal_private": {
            "BACKEND": "storages.backends.s3.S3Storage",
            "OPTIONS": {
                "bucket_name": bucket, "endpoint_url": endpoint,
                "access_key": "fixture", "secret_key": "fixture", "location": "asset-fixtures",
            },
        },
    }
    s3 = storages["withdrawal_private"].connection.meta.client
    s3.create_bucket(Bucket=bucket)

    job = models.Job.objects.create(
        type=models.JobType.REPROCESS_FILES, state=models.JobState.COMPLETED,
        extra={"withdrawal_operation_id": str(operation.pk), "file_ids": [str(file.pk)]},
    )
    operation.phase = models.ReportWithdrawal.Phase.REBUILDING
    operation.rebuild_job = job
    operation.save(update_fields=["phase", "rebuild_job"])
    cleanup_report_graph(file.report_id)
    db = ArangoClient(hosts=settings.ARANGODB_HOST_URL).db(
        settings.ARANGODB_DATABASE + "_database",
        username=settings.ARANGODB_USERNAME, password=settings.ARANGODB_PASSWORD,
    )
    edge_collection = f"{settings.ARANGODB_COLLECTION}_edge_collection"
    if not db.has_collection(edge_collection):
        db.create_collection(edge_collection, edge=True)
    db.collection(f"{settings.ARANGODB_COLLECTION}_vertex_collection").insert({
        "_key": "private-replacement-report", "_record_md5_hash": uuid4().hex,
        "_stixify_report_id": file.report_id, "id": file.report_id,
        "type": "report", "created_by_ref": file.identity_id,
        "object_marking_refs": [models.TLP_LEVEL_STIX_ID_MAPPING[models.TLP_Levels.RED]],
    })
    from io import BytesIO
    from PIL import Image

    png = BytesIO()
    Image.new("RGB", (1, 1)).save(png, format="PNG")
    png_bytes = png.getvalue()
    image = file.images.get()
    image.file.storage.delete(image.file.name)
    image.file.save("picture.png", ContentFile(png_bytes))
    file.markdown_file.storage.delete(file.markdown_file.name)
    file.markdown_file.save("markdown.md", ContentFile(
        b"# Source\n\n![Retain](picture.png)\n\n"
        b"![Remote](https://unrelated.test/image.png) [old][signed]\n\n"
        b"<script>bad()</script>\n\n"
        b"`https://old.test/object?X-Amz-Signature=secret`\n\n"
        b"[signed]: https://old.test/object?X-Amz-Signature=secret\n"
    ), save=False)
    file.save(update_fields=["markdown_file"])

    references = (file.file.name, file.markdown_file.name, file.pdf_file.name)
    manifest = stage_withdrawal_replacements(operation.pk, file.pk, **scope)
    assert manifest["scope"] == "staged_core_replacements_only"
    assert len(manifest["assets"]) == 4
    assert stage_withdrawal_replacements(operation.pk, file.pk, **scope) == manifest
    content_types = {"original": "application/octet-stream", "pdf": "application/pdf",
                     "markdown": "text/markdown", "image": "image/png"}
    for asset in manifest["assets"]:
        key = f"asset-fixtures/withdrawals/{operation.pk}/{asset['role']}-{asset['key_sha256']}"
        assert sha256(key.encode()).hexdigest() == asset["replacement_key_sha256"]
        found = s3.get_object(Bucket=bucket, Key=key)
        with found["Body"] as body:
            assert sha256(body.read()).hexdigest() == asset["sha256"]
        assert found["ContentType"] == content_types[asset["role"]]

    payload = {"operation_id": str(operation.pk), "file_id": str(file.pk), "expected_job_id": str(job.pk),
               "role": "pdf", "head": False, **scope}
    url = "/internal/report-withdrawal/media/"
    settings.REPORT_WITHDRAWAL_PRIVATE_MEDIA_SECRET = "private-fixture-reader"
    assert client.post(url, payload, content_type="application/json").status_code == 404
    settings.REPORT_WITHDRAWAL_PRIVATE_MEDIA_ENABLED = True
    assert client.post(url, payload, content_type="application/json").status_code == 403

    def read(range_spec=None, **changes):
        headers = {"HTTP_AUTHORIZATION": "Bearer private-fixture-reader"}
        if range_spec is not None:
            headers["HTTP_RANGE"] = range_spec
        return client.post(url, {**payload, **changes}, content_type="application/json", **headers)

    pdf = b"synthetic PDF"
    for header, status, data, content_range in (
        (None, 200, pdf, None),
        ("bytes=1-3", 206, pdf[1:4], f"bytes 1-3/{len(pdf)}"),
        ("bytes=-4", 206, pdf[-4:], f"bytes {len(pdf)-4}-{len(pdf)-1}/{len(pdf)}"),
        ("bytes=99-100", 416, b"", f"bytes */{len(pdf)}"),
    ):
        response = read(header)
        assert response.status_code == status
        assert response.headers["X-Withdrawal-Operation"] == str(operation.pk)
        assert response.headers["X-Withdrawal-Job"] == str(job.pk)
        assert response.headers["X-Withdrawal-Asset"] == "pdf"
        assert response.headers.get("Content-Range") == content_range
        assert response.headers["Content-Length"] == str(len(data))
        if response.streaming:
            assert b"".join(response.streaming_content) == data
        else:
            assert response.content == data
    file.pdf_file.storage.delete(file.pdf_file.name)
    response = read(head=True)
    assert response.status_code == 200 and not response.content
    assert response.headers["Content-Length"] == str(len(pdf))
    assert "no-store" in response.headers["Cache-Control"]
    response = read()
    assert b"".join(response.streaming_content) == pdf
    assert read(expected_job_id=str(uuid4())).status_code == 404
    assert read(original_sha256="b" * 64).status_code == 404

    file.file.storage.delete(file.file.name)
    response = read(role="original")
    assert response.status_code == 200
    assert response.headers["Content-Type"] == "application/octet-stream"
    assert response.headers["Content-Disposition"] == 'attachment; filename="original"'
    assert response.headers["X-Withdrawal-Asset"] == "original"
    assert b"".join(response.streaming_content) == b"exact original bytes"
    head = read(role="original", head=True)
    assert head.status_code == 200 and head.content == b""
    assert head.headers["Content-Length"] == str(len(b"exact original bytes"))
    assert read("bytes=0-1", role="original").status_code == 400
    file.markdown_file.storage.delete(file.markdown_file.name)
    image.file.storage.delete(image.file.name)
    asset_id = next(item["key_sha256"] for item in manifest["assets"] if item["role"] == "image")
    response = read(role="markdown")
    assert response.status_code == 200
    markdown = b"".join(response.streaming_content).decode()
    assert f"../withdrawal-image/{operation.pk}/{asset_id}/" in markdown
    assert "Source" in markdown and "Image omitted" in markdown
    assert all(value not in markdown for value in ("https://", "secret", "<script>", "[signed]:"))
    reply = read(role="image", asset_id=asset_id)
    assert reply.status_code == 200
    assert reply.headers["Content-Type"] == "image/png"
    assert reply.headers["X-Withdrawal-Asset-Key"] == asset_id
    assert b"".join(reply.streaming_content) == png_bytes
    assert read(role="image", asset_id="d" * 64).status_code == 404


    from io import BytesIO
    from botocore.client import BaseClient

    sdk_call = BaseClient._make_api_call
    for problem in ("unexpected_etag", "unexpected_range", "unexpected_length", "corrupt_bytes"):
        def mutate_response(sdk, operation, parameters):
            reply = sdk_call(sdk, operation, parameters)
            if operation == "GetObject" and "Range" in parameters:
                if problem == "unexpected_etag":
                    reply["ETag"] = '"unbound"'
                elif problem == "unexpected_range":
                    reply["ContentRange"] = "bytes 0-0/1"
                elif problem == "unexpected_length":
                    reply["ContentLength"] += 1
                else:
                    with reply["Body"] as body:
                        content = body.read()
                    reply["Body"] = BytesIO(bytes([content[0] ^ 1]) + content[1:])
            return reply

        with monkeypatch.context() as transport:
            transport.setattr(BaseClient, "_make_api_call", mutate_response)
            denial = read("bytes=1-3")
            assert denial.status_code == 404
            assert denial.content == b""

    from dataclasses import replace
    from django.db import transaction
    from django.utils import timezone
    from stixify.web.withdrawal_retirement import (
        RetirementObservation, _finalize_retirement, _record_retirement_observation, canonical_digest,
    )

    now = timezone.now()
    observation = RetirementObservation(
        operation_id=operation.pk, file_id=UUID(str(file.pk)), identity_id=file.identity_id,
        original_sha256=file.original_sha256, rebuild_job_id=job.pk,
        manifest_sha256=canonical_digest(manifest),
        provider_epoch_sha256="a" * 64, provider_route_evidence_sha256="b" * 64,
        legacy_inventory_sha256="c" * 64, owner_access_evidence_sha256="d" * 64,
        hosted_inventory_sha256="1" * 64, hosted_alias_coverage_sha256="2" * 64,
        verifier_revision="e" * 40, preflight_at=now, writer_cutoff_at=now, verified_at=now,
    )
    for invalid in (
        {}, replace(observation, operation_id=uuid4()), replace(observation, rebuild_job_id=uuid4()),
        replace(observation, manifest_sha256="0" * 64), replace(observation, preflight_at=now.replace(tzinfo=None)),
    ):
        with pytest.raises(WithdrawalConflict):
            _record_retirement_observation(invalid)
    operation.refresh_from_db()
    assert operation.retirement_receipt is None
    receipt_digest = _record_retirement_observation(observation)
    assert _record_retirement_observation(observation) == receipt_digest
    with pytest.raises(WithdrawalConflict, match="recorded receipt"):
        _record_retirement_observation(replace(observation, provider_epoch_sha256="f" * 64))
    operation.refresh_from_db()
    receipt = operation.retirement_receipt
    assert receipt["publication_generation"] == str(operation.pk)
    assert receipt["hosted_inventory_sha256"] == observation.hosted_inventory_sha256
    assert receipt["hosted_alias_coverage_sha256"] == observation.hosted_alias_coverage_sha256
    assert receipt["sha256"] == canonical_digest({key: value for key, value in receipt.items() if key != "sha256"})
    assert receipt["sha256"] == receipt_digest
    assert operation.phase == models.ReportWithdrawal.Phase.REBUILDING

    settings.REPORT_WITHDRAWAL_STATUS_SECRET = "fixture-status"
    terminal_fields = {
        "retirement_receipt_sha256": receipt_digest,
        "replacement_manifest_sha256": observation.manifest_sha256,
        "hosted_inventory_sha256": observation.hosted_inventory_sha256,
        "hosted_alias_coverage_sha256": observation.hosted_alias_coverage_sha256,
    }

    def authenticated_status(**changes):
        return client.post(
            "/internal/report-withdrawal/status/",
            {
                **scope, "operation_id": str(operation.pk), "file_id": str(file.pk),
                "expected_job_id": str(job.pk), **changes,
            },
            content_type="application/json", HTTP_AUTHORIZATION="Bearer fixture-status",
        )

    graph_only = authenticated_status().json()
    assert graph_only["graph_verified"]
    assert not terminal_fields.keys() & graph_only.keys()

    finalize_args = {**scope, "rebuild_job_id": job.pk, "receipt_sha256": receipt_digest}
    with pytest.raises(WithdrawalConflict, match="No authoritative"):
        _finalize_retirement(operation.pk, file.pk, **finalize_args)
    with monkeypatch.context() as fixture_verifier:
        fixture_verifier.setattr(
            "stixify.web.withdrawal_retirement._provider_observation_is_authoritative",
            lambda current, stored: current.pk == operation.pk and stored == receipt,
        )
        with pytest.raises(WithdrawalConflict, match="No authoritative"):
            _finalize_retirement(operation.pk, file.pk, **{**finalize_args, "receipt_sha256": "0" * 64})
        with transaction.atomic():
            operation.replacement_manifest = {**manifest, "destination_sha256": "0" * 64}
            operation.save(update_fields=["replacement_manifest"])
            with pytest.raises(WithdrawalConflict, match="No authoritative"):
                _finalize_retirement(operation.pk, file.pk, **finalize_args)
            operation.replacement_manifest = manifest
            operation.save(update_fields=["replacement_manifest"])
            assert _finalize_retirement(operation.pk, file.pk, **finalize_args) == receipt_digest
            operation.refresh_from_db()
            assert operation.phase == models.ReportWithdrawal.Phase.COMPLETED
            completed_at = operation.completed_at
            assert completed_at is not None
            assert _finalize_retirement(operation.pk, file.pk, **finalize_args) == receipt_digest
            operation.refresh_from_db()
            assert operation.completed_at == completed_at
            response = authenticated_status()
            assert response.status_code == 200
            report = response.json()
            assert report["graph_verified"] is True
            assert {key: report[key] for key in terminal_fields} == terminal_fields
            snapshot = report["report_snapshot"]
            assert snapshot["id"] == file.report_id
            assert snapshot["type"] == "report"
            assert snapshot["created_by_ref"] == file.identity_id
            assert snapshot["object_marking_refs"] == [models.TLP_LEVEL_STIX_ID_MAPPING[models.TLP_Levels.RED]]
            assert "_stixify_report_id" not in snapshot
            assert not terminal_fields.keys() & authenticated_status(expected_job_id=None).json().keys()
            assert authenticated_status(expected_job_id=str(uuid4())).status_code == 404
            operation.retirement_receipt = {**receipt, "hosted_inventory_sha256": "f" * 64}
            operation.save(update_fields=["retirement_receipt"])
            assert not terminal_fields.keys() & authenticated_status().json().keys()
            operation.retirement_receipt = receipt
            operation.save(update_fields=["retirement_receipt"])
            fixture_verifier.setattr(
                "stixify.web.withdrawal_retirement._provider_observation_is_authoritative",
                lambda *_: False,
            )
            assert not terminal_fields.keys() & authenticated_status().json().keys()
            transaction.set_rollback(True)

    pdf_asset = next(asset for asset in manifest["assets"] if asset["role"] == "pdf")
    key = f"asset-fixtures/withdrawals/{operation.pk}/pdf-{pdf_asset['key_sha256']}"
    s3.put_object(Bucket=bucket, Key=key, Body=b"different bytes")
    assert read().status_code == 404
    with s3.get_object(Bucket=bucket, Key=key)["Body"] as body:
        assert body.read() == b"different bytes"
    with pytest.raises(WithdrawalConflict, match="media retirement"):
        complete_report_withdrawal(operation.pk)
    operation.refresh_from_db()
    file.refresh_from_db()
    assert operation.phase == models.ReportWithdrawal.Phase.REBUILDING
    assert operation.completed_at is None
    assert references == (file.file.name, file.markdown_file.name, file.pdf_file.name)

    from django.utils import timezone
    from stixify.web.serializers import FileSerializer

    operation.phase = models.ReportWithdrawal.Phase.COMPLETED
    operation.completed_at = timezone.now()
    operation.save(update_fields=["phase", "completed_at"])
    assert read(role="original").status_code == 404
    snapshot = FileSerializer(models.File.objects.get(pk=file.pk)).data
    assert snapshot["download_url"] is None and snapshot["archived_pdf"] is None
    monkeypatch.setattr(
        "stixify.web.withdrawal_retirement._provider_observation_is_authoritative",
        lambda candidate, stored: candidate.pk == operation.pk and stored == receipt,
    )
    operation.retirement_receipt = {**receipt, "hosted_inventory_sha256": "f" * 64}
    operation.save(update_fields=["retirement_receipt"])
    assert read(role="original").status_code == 404
    operation.retirement_receipt = receipt
    operation.save(update_fields=["retirement_receipt"])
    response = read(role="original")
    assert response.status_code == 200
    assert b"".join(response.streaming_content) == b"exact original bytes"


@pytest.fixture
def producer_fixture(archive, monkeypatch):
    from stixify.web.views import ReportView
    from stixify.web.withdrawal_retirement import ApprovedRetirementFixture, canonical_digest

    file, operation, scope = archive
    job = models.Job.objects.create(
        type=models.JobType.REPROCESS_FILES, state=models.JobState.COMPLETED,
        extra={"withdrawal_operation_id": str(operation.pk), "file_ids": [str(file.pk)]},
    )
    operation.phase = models.ReportWithdrawal.Phase.REBUILDING
    operation.rebuild_job = job
    operation.replacement_manifest = {
        "scope": "staged_core_replacements_only",
        "operation_id": str(operation.pk), "file_id": str(file.pk), "report_id": file.report_id,
        "rebuild_job_id": str(job.pk), **scope,
        "assets": [{"role": "original", "sha256": file.original_sha256}],
    }
    operation.save(update_fields=["phase", "rebuild_job", "replacement_manifest"])
    graph_checks = []

    def graph_is_red(report_id, identity_id):
        graph_checks.append((report_id, identity_id))
        return True

    monkeypatch.setattr(ReportView, "withdrawal_graph_is_red", graph_is_red)
    pin = ApprovedRetirementFixture(
        operation_id=operation.pk, file_id=UUID(str(file.pk)), rebuild_job_id=job.pk,
        manifest_sha256=canonical_digest(operation.replacement_manifest), **scope,
    )
    return file, operation, job, pin, graph_checks


@pytest.mark.django_db
def test_retirement_producer_reads_exact_pinned_scope_without_recording(producer_fixture, monkeypatch):
    from stixify.web.withdrawal_retirement import _resolve_retirement_producer_scope

    file, operation, job, pin, graph_checks = producer_fixture

    def no_storage_read(*args, **kwargs):
        pytest.fail("Producer scope read contacted archive storage")

    monkeypatch.setattr(file.file.storage, "open", no_storage_read)
    monkeypatch.setattr(file.file.storage, "listdir", no_storage_read)
    scope = _resolve_retirement_producer_scope(pin)
    assert scope == {
        "operation_id": str(operation.pk), "publication_generation": str(operation.pk),
        "file_id": str(file.pk), "report_id": file.report_id, "identity_id": file.identity_id,
        "team_id": file.identity_id.removeprefix("identity--"),
        "original_sha256": file.original_sha256, "rebuild_job_id": str(job.pk),
        "core_manifest_sha256": pin.manifest_sha256,
    }
    assert graph_checks == [(file.report_id, file.identity_id)]
    assert _resolve_retirement_producer_scope(pin) == scope
    operation.refresh_from_db()
    assert operation.retirement_receipt is None and operation.completed_at is None
    assert operation.phase == models.ReportWithdrawal.Phase.REBUILDING


@pytest.mark.django_db
def test_retirement_producer_refuses_untrusted_inputs_and_changed_pins_before_graph(producer_fixture):
    from dataclasses import replace

    from stixify.web.withdrawal_retirement import _resolve_retirement_producer_scope

    _, _, _, pin, graph_checks = producer_fixture
    for candidate in (
        {}, pin.operation_id,
        replace(pin, operation_id=uuid4()), replace(pin, file_id=uuid4()),
        replace(pin, identity_id=f"identity--{uuid4()}"),
        replace(pin, rebuild_job_id=uuid4()), replace(pin, original_sha256="0" * 64),
        replace(pin, manifest_sha256="0" * 64),
    ):
        with pytest.raises(WithdrawalConflict):
            _resolve_retirement_producer_scope(candidate)
    assert graph_checks == []


@pytest.mark.django_db
def test_retirement_producer_detects_manifest_drift_and_invalid_red_rebuild(producer_fixture, monkeypatch):
    from stixify.web.views import ReportView
    from stixify.web.withdrawal_retirement import _resolve_retirement_producer_scope

    _, operation, job, pin, graph_checks = producer_fixture
    assert _resolve_retirement_producer_scope(pin)["core_manifest_sha256"] == pin.manifest_sha256
    manifest = operation.replacement_manifest
    models.ReportWithdrawal.objects.filter(pk=operation.pk).update(
        replacement_manifest={**manifest, "assets": [{"role": "original", "changed": True}]},
    )
    with pytest.raises(WithdrawalConflict, match="quarantined generation"):
        _resolve_retirement_producer_scope(pin)
    assert len(graph_checks) == 1

    models.ReportWithdrawal.objects.filter(pk=operation.pk).update(replacement_manifest=manifest)
    models.Job.objects.filter(pk=job.pk).update(state=models.JobState.PROCESSING)
    with pytest.raises(WithdrawalConflict, match="verified RED rebuild"):
        _resolve_retirement_producer_scope(pin)
    assert len(graph_checks) == 1

    models.Job.objects.filter(pk=job.pk).update(state=models.JobState.COMPLETED)
    monkeypatch.setattr(ReportView, "withdrawal_graph_is_red", lambda *_: False)
    with pytest.raises(WithdrawalConflict, match="verified RED rebuild"):
        _resolve_retirement_producer_scope(pin)

    models.ReportWithdrawal.objects.filter(pk=operation.pk).update(phase=models.ReportWithdrawal.Phase.COMPLETED)
    with pytest.raises(WithdrawalConflict, match="quarantined generation"):
        _resolve_retirement_producer_scope(pin)


@pytest.fixture
def producer_observation(producer_fixture):
    from django.utils import timezone

    from stixify.web.withdrawal_retirement import RetirementObservation

    _, _, _, pin, _ = producer_fixture
    now = timezone.now()
    return RetirementObservation(
        operation_id=pin.operation_id, file_id=pin.file_id, identity_id=pin.identity_id,
        original_sha256=pin.original_sha256, rebuild_job_id=pin.rebuild_job_id,
        manifest_sha256=pin.manifest_sha256, provider_epoch_sha256="a" * 64,
        provider_route_evidence_sha256="b" * 64, legacy_inventory_sha256="c" * 64,
        owner_access_evidence_sha256="d" * 64, hosted_inventory_sha256="1" * 64,
        hosted_alias_coverage_sha256="2" * 64, verifier_revision="e" * 40,
        preflight_at=now, writer_cutoff_at=now, verified_at=now,
    )


@pytest.mark.django_db
def test_build_retirement_receipt_matches_recorder_without_writes_or_authority(
    producer_fixture, producer_observation, monkeypatch,
):
    from dataclasses import replace
    from datetime import timedelta, timezone

    from stixify.web.withdrawal_retirement import (
        _build_retirement_receipt, _provider_observation_is_authoritative,
        _record_retirement_observation, _resolve_retirement_producer_scope, canonical_digest,
    )

    file, operation, _, pin, _ = producer_fixture
    scope = _resolve_retirement_producer_scope(pin)

    def unexpected_storage(*args, **kwargs):
        pytest.fail("The candidate receipt builder contacted archive storage")

    monkeypatch.setattr(file.file.storage, "open", unexpected_storage)
    monkeypatch.setattr(file.file.storage, "listdir", unexpected_storage)
    receipt = _build_retirement_receipt(producer_observation, fixture=pin)
    ref = producer_observation.verified_at.astimezone(timezone(timedelta(hours=5)))
    assert _build_retirement_receipt(replace(producer_observation, verified_at=ref), fixture=pin) == receipt
    for field in ("operation_id", "publication_generation", "file_id", "report_id", "identity_id",
                  "original_sha256", "rebuild_job_id"):
        assert receipt[field] == scope[field]
    assert receipt["manifest_sha256"] == scope["core_manifest_sha256"]
    assert receipt["sha256"] == canonical_digest({key: value for key, value in receipt.items() if key != "sha256"})
    operation.refresh_from_db()
    assert operation.retirement_receipt is None and operation.completed_at is None
    assert operation.phase == models.ReportWithdrawal.Phase.REBUILDING
    assert not _provider_observation_is_authoritative(operation, receipt)
    assert _record_retirement_observation(producer_observation) == receipt["sha256"]
    operation.refresh_from_db()
    assert operation.retirement_receipt == receipt
    assert _build_retirement_receipt(producer_observation, fixture=pin) == receipt
    with pytest.raises(WithdrawalConflict, match="recorded receipt"):
        _build_retirement_receipt(replace(producer_observation, provider_epoch_sha256="f" * 64), fixture=pin)


@pytest.mark.django_db
def test_build_retirement_receipt_refuses_substitution_and_held_scope_drift(
    producer_fixture, producer_observation,
):
    from dataclasses import replace
    from datetime import timedelta

    from stixify.web.withdrawal_retirement import _build_retirement_receipt

    _, operation, job, pin, graph_checks = producer_fixture
    for change in (
        {"operation_id": uuid4()}, {"file_id": uuid4()}, {"rebuild_job_id": uuid4()},
        {"identity_id": f"identity--{uuid4()}"}, {"original_sha256": "0" * 64},
        {"manifest_sha256": "0" * 64},
    ):
        with pytest.raises(WithdrawalConflict, match="approved fixture"):
            _build_retirement_receipt(replace(producer_observation, **change), fixture=pin)
    with pytest.raises(WithdrawalConflict, match="approved internal retirement fixture"):
        _build_retirement_receipt(producer_observation, fixture=pin.operation_id)
    assert graph_checks == []
    before_operation = operation.created_at - timedelta(seconds=1)
    with pytest.raises(WithdrawalConflict, match="predates"):
        _build_retirement_receipt(replace(
            producer_observation, preflight_at=before_operation,
            writer_cutoff_at=before_operation, verified_at=before_operation,
        ), fixture=pin)
    models.Job.objects.filter(pk=job.pk).update(state=models.JobState.PROCESSING)
    with pytest.raises(WithdrawalConflict, match="verified RED rebuild"):
        _build_retirement_receipt(producer_observation, fixture=pin)
    operation.refresh_from_db()
    assert operation.retirement_receipt is None and operation.completed_at is None
