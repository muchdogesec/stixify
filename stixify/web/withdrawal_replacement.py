"""Stage exact withdrawal assets. Route changes and retirement are separate."""

from hashlib import sha256
from mimetypes import guess_type
from tempfile import SpooledTemporaryFile

from botocore.exceptions import ClientError
from django.core.files.storage import storages
from django.core.files.storage.handler import InvalidStorageError
from django.db import transaction
from storages.backends.s3 import S3Storage

from stixify.web.withdrawal_inventory import verify_core_storage_snapshot
from stixify.web.withdrawals import WithdrawalConflict, _verified_red_graph, lock_withdrawal_scope


def _verify_bytes(stream, asset, copy=None):
    size = 0
    digest = sha256()
    while block := stream.read(1024 * 1024):
        size += len(block)
        if size > asset["size"]:
            raise WithdrawalConflict("Replacement bytes do not match the withdrawal inventory")
        digest.update(block)
        if copy is not None:
            copy.write(block)
    if size != asset["size"] or digest.hexdigest() != asset["sha256"]:
        raise WithdrawalConflict("Replacement bytes do not match the withdrawal inventory")


def _destination_exists(client, bucket, key, asset):
    try:
        response = client.get_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in {"NoSuchKey", "NotFound"}:
            return False
        raise
    with response["Body"] as stream:
        _verify_bytes(stream, asset)
    return True


def private_withdrawal_storage(file):
    try:
        destination = storages["withdrawal_private"]
    except InvalidStorageError:
        raise WithdrawalConflict("Withdrawal replacement storage is unavailable") from None
    if (
        not isinstance(destination, S3Storage)
        or destination.custom_domain
        or not destination.bucket_name
        or destination.bucket_name == getattr(file.file.storage, "bucket_name", None)
    ):
        raise WithdrawalConflict("Withdrawal replacements require a separate private destination")

    return destination


def withdrawal_replacement_key(destination, operation_id, asset):
    relative_key = f"withdrawals/{operation_id}/{asset['role']}-{asset['key_sha256']}"
    return "/".join(filter(None, (destination.location.strip("/"), relative_key)))


def withdrawal_storage_digest(storage):
    endpoint = storage.connection.meta.client.meta.endpoint_url.rstrip("/")
    return sha256(f"{endpoint}/{storage.bucket_name}".encode()).hexdigest()


@transaction.atomic
def stage_withdrawal_replacements(operation_id, file_id, *, identity_id, original_sha256):
    """Copy known bytes to a dedicated destination, leaving references untouched."""
    operation, file = lock_withdrawal_scope(
        operation_id, file_id, identity_id=identity_id, original_sha256=original_sha256,
    )
    inventory = verify_core_storage_snapshot(
        operation_id, file_id, identity_id=identity_id, original_sha256=original_sha256,
    )
    destination = private_withdrawal_storage(file)
    if not _verified_red_graph(operation, file):
        raise WithdrawalConflict("A verified RED rebuild is required before staging")
    fields = [file.file, file.markdown_file, file.pdf_file, *(image.file for image in file.images.all())]
    sources = {sha256(f"files/{field.name}".encode()).hexdigest(): field for field in fields if field}
    assets_with_keys = [
        (asset, withdrawal_replacement_key(destination, operation.pk, asset))
        for asset in inventory["assets"]
    ]
    manifest = {
        **inventory,
        "scope": "staged_core_replacements_only",
        "assets": [
            {**asset, "replacement_key_sha256": sha256(key.encode()).hexdigest()}
            for asset, key in assets_with_keys
        ],
        "rebuild_job_id": str(operation.rebuild_job_id),
        "destination_sha256": withdrawal_storage_digest(destination),
    }
    if operation.replacement_manifest is not None and operation.replacement_manifest != manifest:
        raise WithdrawalConflict("The staged inventory differs from the bound replacement manifest")

    try:
        client = destination.connection.meta.client
        for asset, key in assets_with_keys:
            source = sources[asset["key_sha256"]]
            content_type = {
                "original": file.mimetype,
                "pdf": "application/pdf",
                "markdown": "text/markdown",
            }.get(asset["role"], guess_type(source.name)[0]) or "application/octet-stream"
            if not _destination_exists(client, destination.bucket_name, key, asset):
                with SpooledTemporaryFile(max_size=1024 * 1024) as staged, source.open("rb") as stream:
                    _verify_bytes(stream, asset, staged)
                    staged.seek(0)
                    try:
                        client.put_object(
                            Bucket=destination.bucket_name, Key=key, Body=staged,
                            ContentType=content_type, IfNoneMatch="*",
                        )
                    except ClientError as error:
                        if error.response.get("Error", {}).get("Code") != "PreconditionFailed":
                            raise
                if not _destination_exists(client, destination.bucket_name, key, asset):
                    raise WithdrawalConflict("A staged replacement could not be read back")
    except WithdrawalConflict:
        raise
    except Exception:
        raise WithdrawalConflict("Could not verify withdrawal replacement storage") from None

    if operation.replacement_manifest is None:
        operation.replacement_manifest = manifest
        operation.save(update_fields=["replacement_manifest"])
    return manifest
