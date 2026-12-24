"""Read an exact staged PDF from Core’s bound replacement inventory."""

from hashlib import sha256
import json
import re
from secrets import compare_digest
from tempfile import SpooledTemporaryFile
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse, StreamingHttpResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from stixify.web.withdrawal_inventory import MAX_BYTES
from stixify.web.withdrawal_replacement import (
    _verify_bytes, private_withdrawal_storage, withdrawal_replacement_key, withdrawal_storage_digest,
)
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


@transaction.atomic
def _read_private_pdf(operation_id, file_id, expected_job_id, identity_id, original_sha256, output):
    kwargs = {"identity_id": identity_id, "original_sha256": original_sha256}
    operation, file = lock_withdrawal_scope(operation_id, file_id, **kwargs)
    if operation.rebuild_job_id != expected_job_id or not _verified_red_graph(operation, file):
        raise WithdrawalConflict("The exact RED rebuild is unavailable")

    inventory = operation.replacement_manifest
    expected = {
        "operation_id": str(operation.pk), "file_id": str(file.pk), "report_id": file.report_id,
        "identity_id": identity_id, "original_sha256": original_sha256,
        "rebuild_job_id": str(expected_job_id), "scope": "staged_core_replacements_only",
    }
    if not isinstance(inventory, dict) or any(inventory.get(key) != value for key, value in expected.items()):
        raise WithdrawalConflict("No bound replacement inventory is available")
    role = "original" if inventory["pdf_served_from_original"] else "pdf"
    asset = next((asset for asset in inventory["assets"] if asset["role"] == role), None)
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
    with storage.connection.meta.client.get_object(Bucket=storage.bucket_name, Key=key)["Body"] as body:
        _verify_bytes(body, asset, output)
    return asset["size"]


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
        if (
            identity_id != f'identity--{UUID(identity_id.removeprefix("identity--"))}'
            or not re.fullmatch(r"[0-9a-f]{64}", original_sha256)
            or payload["role"] != "pdf"
            or type(head) is not bool
            or (head and request.headers.get("Range"))
        ):
            raise ValueError
    except (ValueError, TypeError, AttributeError, KeyError):
        return HttpResponse(status=400)

    output = SpooledTemporaryFile(max_size=1024 * 1024)
    try:
        size = _read_private_pdf(operation_id, file_id, expected_job_id, identity_id, original_sha256, output)
    except Exception:
        output.close()
        return HttpResponse(status=404)

    headers = {
        "X-Withdrawal-Operation": str(operation_id),
        "X-Withdrawal-Job": str(expected_job_id),
        "X-Withdrawal-Asset": "pdf",
        "Accept-Ranges": "bytes",
    }
    range_header = request.headers.get("Range")
    interval = _interval(range_header, size)
    if interval is None:
        output.close()
        headers.update({"Content-Range": f"bytes */{size}", "Content-Length": "0"})
        return HttpResponse(status=416, headers=headers, content_type="application/pdf")
    offset, end = interval
    headers["Content-Length"] = str(end - offset + 1)
    if range_header:
        headers["Content-Range"] = f"bytes {offset}-{end}/{size}"
    if head:
        output.close()
        return HttpResponse(headers=headers, content_type="application/pdf")
    return StreamingHttpResponse(
        _PDFSlice(output, offset, end - offset + 1), status=206 if range_header else 200,
        headers=headers, content_type="application/pdf",
    )
