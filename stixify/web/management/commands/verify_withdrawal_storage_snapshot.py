"""Verify current Core archive references for an exact quarantined operation."""

import json
import re
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from stixify.web.withdrawal_inventory import verify_core_storage_snapshot
from stixify.web.withdrawals import WithdrawalConflict


class Command(BaseCommand):
    help = (
        "Read-only operator check of current Core storage. "
        "The output cannot authorize media retirement or reopening."
    )

    def add_arguments(self, parser):
        parser.add_argument("operation_id")
        parser.add_argument("file_id")
        parser.add_argument("--identity-id", required=True)
        parser.add_argument("--original-sha256", required=True)

    def handle(self, operation_id, file_id, identity_id, original_sha256, **options):
        try:
            operation_id = UUID(str(operation_id))
            file_id = UUID(str(file_id))
            identity_uuid = UUID(identity_id.removeprefix("identity--"))
            if identity_id != f"identity--{identity_uuid}" or not re.fullmatch(r"[0-9a-f]{64}", original_sha256):
                raise ValueError
        except (AttributeError, TypeError, ValueError):
            raise CommandError("A valid exact withdrawal scope is required.") from None

        try:
            snapshot = verify_core_storage_snapshot(
                operation_id, file_id, identity_id=identity_id, original_sha256=original_sha256,
            )
        except WithdrawalConflict as error:
            raise CommandError(str(error)) from None

        self.stdout.write(json.dumps(snapshot, sort_keys=True))
