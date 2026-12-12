from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from stixify.classifier import tasks
from stixify.classifier.evaluation import parse_reviewed_pairs
import json

import logging
logging.basicConfig()
logging.getLogger(__name__).setLevel(logging.INFO)

class Command(BaseCommand):
    help = "Run HDBSCAN clustering once within a tracked Job context."

    def add_arguments(self, parser):
        parser.add_argument(
            "--preview",
            action="store_true",
            help="Count candidate topics and required label calls without publishing or calling a provider.",
        )
        parser.add_argument(
            "--evaluation-file", type=Path,
            help="Score a staff-reviewed JSON pair set during the provider-free preview.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            default=False,
            help="Force clustering even if no new embeddings have been added since the last run.",
        )
        parser.add_argument(
            "--workers",
            type=int,
            default=12,
            help="Number of worker threads to use for concurrent labelling of clusters.",
        )

    def handle(self, *args, **options):
        evaluation_file = options["evaluation_file"]
        if evaluation_file and not options["preview"]:
            raise CommandError("--evaluation-file requires --preview")
        if options["preview"]:
            reviewed_pairs = None
            if evaluation_file:
                try:
                    reviewed_pairs = parse_reviewed_pairs(json.loads(evaluation_file.read_text()))
                except (OSError, ValueError) as exc:
                    raise CommandError(f"Cannot load reviewed pairs: {exc}") from exc
            self.stdout.write(json.dumps(tasks.preview_topic_clusters(reviewed_pairs=reviewed_pairs)))
            return

        force = options["force"]
        workers = options["workers"]

        self.stdout.write("Running clustering once...")
        tasks.run_clustering(
            force=force,
            workers=workers,
        )
        self.stdout.write(self.style.SUCCESS("Done."))
