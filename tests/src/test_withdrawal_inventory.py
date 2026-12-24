from hashlib import sha256
from uuid import uuid4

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
def test_stage_exact_replacements_across_local_s3_transport(archive, settings):
    import os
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
    client = storages["withdrawal_private"].connection.meta.client
    client.create_bucket(Bucket=bucket)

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
        found = client.get_object(Bucket=bucket, Key=key)
        with found["Body"] as body:
            assert sha256(body.read()).hexdigest() == asset["sha256"]
        assert found["ContentType"] == content_types[asset["role"]]

    client.put_object(Bucket=bucket, Key=key, Body=b"different bytes")
    with pytest.raises(WithdrawalConflict, match="bytes do not match"):
        stage_withdrawal_replacements(operation.pk, file.pk, **scope)
    with client.get_object(Bucket=bucket, Key=key)["Body"] as body:
        assert body.read() == b"different bytes"
    with pytest.raises(WithdrawalConflict, match="media retirement"):
        complete_report_withdrawal(operation.pk)
    operation.refresh_from_db()
    file.refresh_from_db()
    assert operation.phase == models.ReportWithdrawal.Phase.QUARANTINED
    assert operation.completed_at is None
    assert references == (file.file.name, file.markdown_file.name, file.pdf_file.name)
