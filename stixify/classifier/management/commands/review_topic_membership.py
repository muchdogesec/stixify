import json
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from stixify.classifier.reviewed_membership import review_topic_membership


class Command(BaseCommand):
    help = "Preview, apply or revert one reviewed addition to an existing public topic."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=("preview", "apply", "revert"))
        parser.add_argument("topic_id", type=UUID)
        parser.add_argument("report_id", type=UUID)
        parser.add_argument("--review-checkpoint")

    def handle(self, action, topic_id, report_id, review_checkpoint, **options):
        try:
            result = review_topic_membership(action, topic_id, report_id, review_checkpoint)
        except ValueError as error:
            raise CommandError(str(error)) from error
        self.stdout.write(json.dumps(result))
