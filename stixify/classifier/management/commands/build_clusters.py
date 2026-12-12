from django.core.management.base import BaseCommand

from stixify.classifier import tasks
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
        if options["preview"]:
            self.stdout.write(json.dumps(tasks.preview_topic_clusters()))
            return

        force = options["force"]
        workers = options["workers"]

        self.stdout.write("Running clustering once...")
        tasks.run_clustering(
            force=force,
            workers=workers,
        )
        self.stdout.write(self.style.SUCCESS("Done."))
