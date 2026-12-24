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
from stixify.web.withdrawals import WithdrawalConflict, lock_withdrawal_scope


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


@transaction.atomic
def stage_withdrawal_replacements(operation_id, file_id, *, identity_id, original_sha256):
    """Copy known bytes to a dedicated destination, leaving references untouched."""
    operation, file = lock_withdrawal_scope(
        operation_id, file_id, identity_id=identity_id, original_sha256=original_sha256,
    )
    inventory = verify_core_storage_snapshot(
        operation_id, file_id, identity_id=identity_id, original_sha256=original_sha256,
    )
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

    fields = [file.file, file.markdown_file, file.pdf_file, *(image.file for image in file.images.all())]
    sources = {sha256(f"files/{field.name}".encode()).hexdigest(): field for field in fields if field}
    replacements = []
    try:
        client = destination.connection.meta.client
        for asset in inventory["assets"]:
            source = sources[asset["key_sha256"]]
            content_type = {
                "original": file.mimetype,
                "pdf": "application/pdf",
                "markdown": "text/markdown",
            }.get(asset["role"], guess_type(source.name)[0]) or "application/octet-stream"
            relative_key = f"withdrawals/{operation.pk}/{asset['role']}-{asset['key_sha256']}"
            key = "/".join(filter(None, (destination.location.strip("/"), relative_key)))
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
            replacements.append({**asset, "replacement_key_sha256": sha256(key.encode()).hexdigest()})
    except WithdrawalConflict:
        raise
    except Exception:
        raise WithdrawalConflict("Could not verify withdrawal replacement storage") from None

    return {**inventory, "scope": "staged_core_replacements_only", "assets": replacements}
