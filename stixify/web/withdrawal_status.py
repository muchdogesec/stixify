"""Read an operation and verify its current RED graph without lifting quarantine."""

import json
import re
from secrets import compare_digest
from uuid import UUID

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from stixify.web.withdrawals import WithdrawalConflict, read_report_withdrawal


@csrf_exempt
@never_cache
@require_POST
def internal_withdrawal_status(request):
    secret = settings.REPORT_WITHDRAWAL_STATUS_SECRET
    if not secret:
        return JsonResponse({}, status=404)

    authorization = request.headers.get("Authorization", "")
    if not compare_digest(authorization.encode(), f"Bearer {secret}".encode()):
        return JsonResponse({}, status=403)
    if request.content_type != "application/json":
        return JsonResponse({}, status=415)
    if len(request.body) > 8192:
        return JsonResponse({}, status=413)

    try:
        payload = json.loads(request.body)
        operation_id = UUID(payload["operation_id"])
        file_id = UUID(payload["file_id"])
        identity_id = payload["identity_id"]
        original_sha256 = payload["original_sha256"]
        expected_job_id = payload.get("expected_job_id")
        if expected_job_id is not None:
            expected_job_id = UUID(expected_job_id)
        if identity_id != f'identity--{UUID(identity_id.removeprefix("identity--"))}':
            raise ValueError
        if not re.fullmatch(r"[0-9a-f]{64}", original_sha256):
            raise ValueError
    except (ValueError, TypeError, AttributeError, KeyError):
        return JsonResponse({}, status=400)

    try:
        status = read_report_withdrawal(
            operation_id, file_id, identity_id=identity_id, original_sha256=original_sha256,
            expected_job_id=expected_job_id,
        )
    except WithdrawalConflict:
        return JsonResponse({}, status=404)
    return JsonResponse(status)
