from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from stixify.worker.cve_reconciliation import reconcile_cves


class Command(BaseCommand):
    help = "Find and repair missing or provisional CVEs from saved extractions."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--report-id", type=UUID, action="append")

    def handle(self, *args, **options):
        result = reconcile_cves(
            backfill=True, dry_run=options["dry_run"], report_ids=options["report_id"]
        )
        self.stdout.write(" ".join(f"{key}={value}" for key, value in result.items()))
        if result["failed"] or result["lookup_failed"]:
            raise CommandError("Some reports or Vulmatch lookups failed CVE reconciliation")
