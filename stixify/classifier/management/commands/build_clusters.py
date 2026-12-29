from pathlib import Path
from uuid import UUID
import re

from django.core.management.base import BaseCommand, CommandError

from stixify.classifier import tasks
from stixify.classifier.evaluation import parse_reviewed_pairs, public_review_evidence
from stixify.classifier.reviewed_append import reviewed_topic_append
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
            "--review-evidence", action="store_true",
            help="Export public pair evidence with the expected outcomes hidden.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            default=False,
            help="Force clustering even if no new embeddings have been added since the last run.",
        )
        parser.add_argument(
            "--reviewed-selection", choices=("eom", "leaf"),
            help="Preview or rebuild the cap-limited interleaved two-report shortlist.",
        )
        parser.add_argument(
            "--exclude-reviewed-report", action="append", type=UUID, default=[],
            help="Omit a reviewed public report UUID from the selected candidate. Repeat as needed.",
        )
        parser.add_argument(
            "--review-checkpoint",
            help="Require publication to match this approved public preview digest.",
        )
        parser.add_argument(
            "--append-candidate", type=int,
            help="Review or add one disjoint candidate by its one-based reviewed shortlist position.",
        )
        parser.add_argument(
            "--append-label",
            help="Curator-approved label for the new topic. No label provider is called.",
        )
        parser.add_argument(
            "--append-description", default="",
            help="Curator-approved description for the new topic.",
        )
        parser.add_argument(
            "--workers",
            type=int,
            default=12,
            help="Number of worker threads to use for concurrent labelling of clusters.",
        )

    def handle(self, *args, **options):
        review_checkpoint = options["review_checkpoint"]
        if options["append_candidate"] is not None:
            self.handle_append(review_checkpoint, options)
            return
        if options["append_label"] is not None or options["append_description"]:
            raise CommandError("Append text requires --append-candidate.")
        if review_checkpoint is not None and (
            options["preview"] or not options["force"] or not re.fullmatch(r"[0-9a-f]{64}", review_checkpoint)
        ):
            raise CommandError("--review-checkpoint requires a preview digest and --force")
        reviewed_selection = options["reviewed_selection"]
        reviewed_exclusions = options["exclude_reviewed_report"]
        if reviewed_exclusions and (not reviewed_selection or options["review_evidence"]):
            raise CommandError("--exclude-reviewed-report requires --reviewed-selection and candidate output")
        if reviewed_selection and not options["preview"] and not review_checkpoint:
            raise CommandError("--reviewed-selection requires --review-checkpoint when publishing")
        evaluation_file = options["evaluation_file"]
        if evaluation_file and not options["preview"]:
            raise CommandError("--evaluation-file requires --preview")
        if options["review_evidence"] and not evaluation_file:
            raise CommandError("--review-evidence requires --preview and --evaluation-file")
        if options["preview"]:
            reviewed_pairs = None
            if evaluation_file:
                try:
                    reviewed_pairs = parse_reviewed_pairs(json.loads(evaluation_file.read_text()))
                except (OSError, ValueError) as exc:
                    raise CommandError(f"Cannot load reviewed pairs: {exc}") from exc
            if options["review_evidence"]:
                try:
                    result = public_review_evidence(reviewed_pairs)
                except ValueError as exc:
                    raise CommandError(str(exc)) from exc
            else:
                result = tasks.preview_topic_clusters(
                    reviewed_pairs=reviewed_pairs, reviewed_selection=reviewed_selection,
                    reviewed_exclusions=reviewed_exclusions,
                )
            self.stdout.write(json.dumps(result))
            return

        force = options["force"]
        workers = options["workers"]

        self.stdout.write("Running clustering once...")
        tasks.run_clustering(
            force=force,
            workers=workers,
            review_checkpoint=review_checkpoint,
            reviewed_selection=reviewed_selection,
            reviewed_exclusions=reviewed_exclusions,
        )
        self.stdout.write(self.style.SUCCESS("Done."))

    def handle_append(self, review_checkpoint, options):
        if options["force"] or options["evaluation_file"] or options["review_evidence"]:
            raise CommandError("Topic append cannot rebuild or export review evidence.")
        if options["preview"]:
            if review_checkpoint is not None:
                raise CommandError("Supply a topic append checkpoint only when publishing.")
        elif not re.fullmatch(r"[0-9a-f]{64}", review_checkpoint or ""):
            raise CommandError("Topic append publication requires its approved preview checkpoint.")
        try:
            result = reviewed_topic_append(
                candidate_number=options["append_candidate"],
                label=options["append_label"],
                description=options["append_description"],
                reviewed_selection=options["reviewed_selection"],
                reviewed_exclusions=options["exclude_reviewed_report"],
                review_checkpoint=review_checkpoint,
            )
        except (ValueError, RuntimeError) as error:
            raise CommandError(str(error)) from error
        self.stdout.write(json.dumps(result))
