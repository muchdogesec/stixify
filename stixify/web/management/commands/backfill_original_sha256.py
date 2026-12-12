from hashlib import file_digest
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from stixify.web.models import File


class Command(BaseCommand):
    help = "Hash a bounded batch of retained original files. Resume with --after."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=100)
        parser.add_argument("--after", type=UUID)

    def handle(self, *args, limit, after, **options):
        if limit < 1:
            raise CommandError("--limit must be positive")
        pending = File.objects.filter(original_sha256__isnull=True).exclude(file="")
        if after is not None:
            pending = pending.filter(pk__gt=after)

        scanned = updated = missing = 0
        for report in pending.order_by("pk").only("file")[:limit]:
            try:
                with report.file.open("rb") as original:
                    digest = file_digest(original, "sha256").hexdigest()
            except FileNotFoundError:
                missing += 1
            else:
                updated += File.objects.filter(
                    pk=report.pk, file=report.file.name, original_sha256__isnull=True,
                ).update(original_sha256=digest)
            scanned += 1
            after = report.pk

        self.stdout.write(f"Scanned {scanned}; updated {updated}; missing originals {missing}.")
        if scanned == limit:
            self.stdout.write(f"Resume with --after {after}")
