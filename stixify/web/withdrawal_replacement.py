"""Stage exact withdrawal assets. Route changes and retirement are separate."""

from hashlib import sha256
from mimetypes import guess_type
import re
from tempfile import SpooledTemporaryFile

from botocore.exceptions import ClientError
from django.core.files.storage import storages
from django.core.files.storage.handler import InvalidStorageError
from django.db import transaction
from storages.backends.s3 import S3Storage

from stixify.web.withdrawal_inventory import verify_core_storage_snapshot
from stixify.web.withdrawals import WithdrawalConflict, _verified_red_graph, lock_withdrawal_scope


PDF_BLOCK_BYTES = 64 * 1024


def read_exact_block(stream, length):
    block = bytearray()
    while len(block) < length:
        data = stream.read(length - len(block))
        if not data:
            break
        block.extend(data)
    if len(block) != length:
        raise WithdrawalConflict("Private PDF returned an incomplete block")
    return block


def valid_etag(etag):
    return isinstance(etag, str) and bool(re.fullmatch(r'"[^"\x00-\x20\x7f]{1,128}"', etag))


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


def _destination_proof(client, bucket, key, asset, *, bind_pdf):
    try:
        response = client.get_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in {"NoSuchKey", "NotFound"}:
            return None
        raise
    with response["Body"] as stream:
        if not bind_pdf:
            _verify_bytes(stream, asset)
            return {}
        etag = response.get("ETag")
        if not valid_etag(etag) or response.get("ContentLength") != asset["size"]:
            raise WithdrawalConflict("Private PDF is missing exact representation metadata")
        full = sha256()
        hashes = []
        for offset in range(0, asset["size"], PDF_BLOCK_BYTES):
            block = read_exact_block(stream, min(PDF_BLOCK_BYTES, asset["size"] - offset))
            hashes.append(sha256(block).hexdigest())
            full.update(block)
        if stream.read(1) or full.hexdigest() != asset["sha256"]:
            raise WithdrawalConflict("Replacement bytes do not match the withdrawal inventory")
    return {"etag": etag, "sha256_blocks": hashes}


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
    bound = operation.replacement_manifest
    bound_pdf = bound.get("pdf_object") if bound is not None else None
    if bound is not None and {key: val for key, val in bound.items() if key != "pdf_object"} != manifest:
        raise WithdrawalConflict("The staged inventory differs from the bound replacement manifest")

    pdf_role = "original" if inventory["pdf_served_from_original"] else "pdf"
    try:
        client = destination.connection.meta.client
        for asset, key in assets_with_keys:
            source = sources[asset["key_sha256"]]
            content_type = {
                "original": file.mimetype,
                "pdf": "application/pdf",
                "markdown": "text/markdown",
            }.get(asset["role"], guess_type(source.name)[0]) or "application/octet-stream"
            bind_pdf = asset["role"] == pdf_role
            proof = _destination_proof(client, destination.bucket_name, key, asset, bind_pdf=bind_pdf)
            if proof is None:
                if bound is not None:
                    raise WithdrawalConflict("A bound replacement is unavailable")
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
                proof = _destination_proof(client, destination.bucket_name, key, asset, bind_pdf=bind_pdf)
                if proof is None:
                    raise WithdrawalConflict("A staged replacement could not be read back")
            if bind_pdf:
                if bound is not None and bound_pdf != proof:
                    raise WithdrawalConflict("The bound private PDF changed")
                manifest["pdf_object"] = proof
    except WithdrawalConflict:
        raise
    except Exception:
        raise WithdrawalConflict("Could not verify withdrawal replacement storage") from None

    if operation.replacement_manifest is None:
        operation.replacement_manifest = manifest
        operation.save(update_fields=["replacement_manifest"])
    return manifest
