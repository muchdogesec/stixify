"""Read an exact staged PDF from Core’s bound replacement inventory."""

from hashlib import sha256
import json
import re
from secrets import compare_digest
from tempfile import SpooledTemporaryFile
from uuid import UUID

from PIL import Image
from django.conf import settings
from django.db import transaction
from django.http import HttpResponse, StreamingHttpResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from stixify.web.models import ReportWithdrawal
from stixify.web.withdrawal_inventory import MAX_BYTES
from stixify.web.withdrawal_markdown import private_markdown
from stixify.web.withdrawal_replacement import (
    PDF_BLOCK_BYTES, _verify_bytes, private_withdrawal_storage, read_exact_block, valid_etag,
    withdrawal_replacement_key, withdrawal_storage_digest,
)
from stixify.web.withdrawal_retirement import _bound_authoritative_receipt
from stixify.web.withdrawals import WithdrawalConflict, _verified_red_graph, lock_withdrawal_scope


class _PDFSlice:
    def __init__(self, file, offset, length):
        self.file = file
        self.length = length
        file.seek(offset)

    def __iter__(self):
        remaining = self.length
        while remaining:
            block = self.file.read(min(remaining, 1024 * 1024))
            if not block:
                raise OSError("Verified PDF ended unexpectedly")
            yield block
            remaining -= len(block)

    def close(self):
        self.file.close()


def _interval(range_header, size):
    if not range_header:
        return 0, size - 1
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", range_header)
    if not match or not any(match.groups()):
        return None
    first, last = match.groups()
    if not first:
        suffix = int(last)
        return (max(size - suffix, 0), size - 1) if suffix else None
    offset = int(first)
    end = min(int(last), size - 1) if last else size - 1
    return (offset, end) if offset <= end else None


def _verified_reopened_media_receipt(operation, file):
    """Bind this read to the same authoritative receipt as terminal status."""
    candidate = operation.retirement_receipt
    return (
        isinstance(candidate, dict)
        and _bound_authoritative_receipt(
            operation, file, operation.rebuild_job_id, candidate.get("sha256"),
        ) is not None
    )


@transaction.atomic
def _read_private_pdf(operation_id, file_id, expected_job_id, identity_id, original_sha256, output, *, head, range_header, media_role, asset_id):
    kwargs = {"identity_id": identity_id, "original_sha256": original_sha256}
    operation, file = lock_withdrawal_scope(operation_id, file_id, **kwargs)
    if operation.rebuild_job_id != expected_job_id or not _verified_red_graph(operation, file):
        raise WithdrawalConflict("The exact RED rebuild is unavailable")

    if operation.phase == ReportWithdrawal.Phase.COMPLETED and (
        operation.completed_at is None or not _verified_reopened_media_receipt(operation, file)
    ):
        raise WithdrawalConflict("The reopened private media receipt is unavailable")

    inventory = operation.replacement_manifest
    expected = {
        "operation_id": str(operation.pk), "file_id": str(file.pk), "report_id": file.report_id,
        "identity_id": identity_id, "original_sha256": original_sha256,
        "rebuild_job_id": str(expected_job_id), "scope": "staged_core_replacements_only",
    }
    if not isinstance(inventory, dict) or any(inventory.get(key) != value for key, value in expected.items()):
        raise WithdrawalConflict("No bound replacement inventory is available")
    role = "original" if media_role == "pdf" and inventory["pdf_served_from_original"] else media_role
    asset = next((
        asset for asset in inventory["assets"]
        if asset["role"] == role and (role != "image" or asset["key_sha256"] == asset_id)
    ), None)
    if asset is None or type(asset["size"]) is not int or not 1 <= asset["size"] <= MAX_BYTES:
        raise WithdrawalConflict("No scoped PDF is available")
    if not re.fullmatch(r"[0-9a-f]{64}", asset["key_sha256"]):
        raise WithdrawalConflict("The staged key is invalid")
    storage = private_withdrawal_storage(file)
    key = withdrawal_replacement_key(storage, operation.pk, asset)
    if (
        inventory["destination_sha256"] != withdrawal_storage_digest(storage)
        or asset["replacement_key_sha256"] != sha256(key.encode()).hexdigest()
    ):
        raise WithdrawalConflict("The staged PDF storage binding changed")
    size = asset["size"]
    if media_role != "pdf":
        # Attachment responses verify the entire immutable staged source
        # before serving bytes. Originals do not support partial requests.
        response = storage.connection.meta.client.get_object(Bucket=storage.bucket_name, Key=key)
        with response["Body"] as body:
            if (
                response["ResponseMetadata"].get("HTTPStatusCode") != 200
                or response.get("ContentLength") != size
            ):
                raise WithdrawalConflict("The staged original metadata changed")
            _verify_bytes(body, asset, output)
        output.seek(0)
        if media_role == "markdown":
            if size > 4 * 1024 * 1024:
                raise WithdrawalConflict("Withdrawal Markdown exceeds its rendering limit")
            image_digests = {item["key_sha256"] for item in inventory["assets"] if item["role"] == "image"}
            images = {}
            for image in file.images.all():
                digest = sha256(f"files/{image.file.name}".encode()).hexdigest()
                if digest in image_digests:
                    images[image.name] = digest if image.name not in images else None
            sanitized = private_markdown(output.read().decode("utf-8"), images, str(operation.pk)).encode()
            output.seek(0)
            output.truncate()
            output.write(sanitized)
            return len(sanitized), 0, "text/markdown; charset=utf-8"
        if media_role == "image":
            image = Image.open(output, formats=("PNG", "JPEG"))
            if image.width * image.height > 16_000_000:
                raise WithdrawalConflict("Withdrawal image exceeds its rendering limit")
            content_type = {"PNG": "image/png", "JPEG": "image/jpeg"}[image.format]
            image.verify()
            return size, 0, content_type
        return size, 0, "application/octet-stream"

    proof = inventory.get("pdf_object")
    if not isinstance(proof, dict) or not valid_etag(proof.get("etag")):
        raise WithdrawalConflict("The staged PDF has no bound object proof")
    hashes = proof.get("sha256_blocks")
    if not isinstance(hashes, list) or len(hashes) != (size + PDF_BLOCK_BYTES - 1) // PDF_BLOCK_BYTES:
        raise WithdrawalConflict("The staged PDF block proof is incomplete")

    client = storage.connection.meta.client
    params = {"Bucket": storage.bucket_name, "Key": key, "IfMatch": proof["etag"]}
    interval = _interval(range_header, size)
    if head or interval is None:
        response = client.head_object(**params)
        if (
            response["ResponseMetadata"].get("HTTPStatusCode") != 200
            or response.get("ETag") != proof["etag"] or response.get("ContentLength") != size
        ):
            raise WithdrawalConflict("The staged PDF metadata changed")
        return size, 0, "application/pdf"

    if not range_header:
        response = client.get_object(**params)
        with response["Body"] as body:
            if (
                response["ResponseMetadata"].get("HTTPStatusCode") != 200
                or response.get("ETag") != proof["etag"] or response.get("ContentLength") != size
            ):
                raise WithdrawalConflict("The staged PDF metadata changed")
            _verify_bytes(body, asset, output)
        return size, 0, "application/pdf"

    start, end = interval
    first, last = start // PDF_BLOCK_BYTES, end // PDF_BLOCK_BYTES
    aligned_start = first * PDF_BLOCK_BYTES
    aligned_end = min(size, (last + 1) * PDF_BLOCK_BYTES) - 1
    response = client.get_object(**params, Range=f"bytes={aligned_start}-{aligned_end}")
    with response["Body"] as body:
        if (
            response["ResponseMetadata"].get("HTTPStatusCode") != 206
            or response.get("ETag") != proof["etag"]
            or response.get("ContentRange") != f"bytes {aligned_start}-{aligned_end}/{size}"
            or response.get("ContentLength") != aligned_end - aligned_start + 1
        ):
            raise WithdrawalConflict("The staged PDF range metadata changed")
        for index in range(first, last + 1):
            block = read_exact_block(body, min(PDF_BLOCK_BYTES, size - index * PDF_BLOCK_BYTES))
            if sha256(block).hexdigest() != hashes[index]:
                raise WithdrawalConflict("The staged PDF range failed digest verification")
            output.write(block)
        if body.read(1):
            raise WithdrawalConflict("The staged PDF range exceeded its verified length")
    return size, aligned_start, "application/pdf"


@csrf_exempt
@never_cache
@require_POST
def internal_withdrawal_pdf(request):
    secret = settings.REPORT_WITHDRAWAL_PRIVATE_MEDIA_SECRET
    if not settings.REPORT_WITHDRAWAL_PRIVATE_MEDIA_ENABLED or not secret:
        return HttpResponse(status=404)
    authorization = request.headers.get("Authorization", "")
    if not compare_digest(authorization.encode(), f"Bearer {secret}".encode()):
        return HttpResponse(status=403)
    if request.content_type != "application/json" or len(request.body) > 8192:
        return HttpResponse(status=400)
    try:
        payload = json.loads(request.body)
        operation_id = UUID(payload["operation_id"])
        file_id = UUID(payload["file_id"])
        expected_job_id = UUID(payload["expected_job_id"])
        identity_id = payload["identity_id"]
        original_sha256 = payload["original_sha256"]
        head = payload["head"]
        role = payload["role"]
        asset_id = payload.get("asset_id")
        if (
            identity_id != f'identity--{UUID(identity_id.removeprefix("identity--"))}'
            or not re.fullmatch(r"[0-9a-f]{64}", original_sha256)
            or role not in ("pdf", "original", "markdown", "image")
            or (role == "image" and not re.fullmatch(r"[0-9a-f]{64}", asset_id))
            or (role != "image" and asset_id is not None)
            or (role != "pdf" and request.headers.get("Range"))
            or type(head) is not bool
            or (head and request.headers.get("Range"))
        ):
            raise ValueError
    except (ValueError, TypeError, AttributeError, KeyError):
        return HttpResponse(status=400)

    output = SpooledTemporaryFile(max_size=1024 * 1024)
    range_header = request.headers.get("Range")
    try:
        size, storage_offset, content_type = _read_private_pdf(
            operation_id, file_id, expected_job_id, identity_id, original_sha256, output,
            head=head, range_header=range_header, media_role=role, asset_id=asset_id,
        )
    except Exception:
        output.close()
        return HttpResponse(status=404)

    headers = {
        "X-Withdrawal-Operation": str(operation_id),
        "X-Withdrawal-Job": str(expected_job_id),
        "X-Withdrawal-Asset": role,
    }
    if asset_id:
        headers["X-Withdrawal-Asset-Key"] = asset_id
    if role == "pdf":
        headers["Accept-Ranges"] = "bytes"
    elif role == "original":
        headers["Content-Disposition"] = 'attachment; filename="original"'
        headers["X-Content-Type-Options"] = "nosniff"
    headers["X-Content-Type-Options"] = "nosniff"
    interval = _interval(range_header, size)
    if interval is None:
        output.close()
        headers.update({"Content-Range": f"bytes */{size}", "Content-Length": "0"})
        return HttpResponse(status=416, headers=headers, content_type=content_type)
    offset, end = interval
    headers["Content-Length"] = str(end - offset + 1)
    if range_header:
        headers["Content-Range"] = f"bytes {offset}-{end}/{size}"
    if head:
        output.close()
        return HttpResponse(headers=headers, content_type=content_type)
    return StreamingHttpResponse(
        _PDFSlice(output, offset - storage_offset, end - offset + 1), status=206 if range_header else 200,
        headers=headers, content_type=content_type,
    )
