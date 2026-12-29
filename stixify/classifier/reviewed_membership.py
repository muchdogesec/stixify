"""Add or revert one approved public topic member while retaining the topic ID."""

from dataclasses import dataclass
from hashlib import sha256
import re
from time import monotonic
from uuid import UUID

import numpy as np
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from stixify.web.models import File

from .evaluation import public_embeddings
from .models import Cluster, DocumentEmbedding, ReviewedTopicMemberChange
from .publication import lock_topic_publication
from .reviewed_append import MAX_HOSTED_EVIDENCE_AGE_SECONDS, _digest, _verify_hosted_members


MAX_TOPIC_MEMBERS = 20
DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class MemberPlan:
    checkpoint: str
    before_digest: str
    after_digest: str
    retained_evidence_digest: str
    embedding_id: UUID
    embedding_ids: tuple[UUID, ...]
    hosted_report_ids: tuple[str, ...]
    new_public_count: int
    pending: bool


def _topic_state(topic, members):
    return {
        "label": topic.label, "description": topic.description,
        "public_member_count": len(members),
        "members": sorted(map(str, members)),
    }


def _eligible_evidence(embedding_ids):
    rows = public_embeddings().filter(pk__in=embedding_ids).order_by("pk").values_list(
        "pk", "file__pk", "embedding", "updated_at", "text", "file__name", "file__summary",
        "file__original_sha256", "file__tlp_level", "file__sources",
    )
    evidence = {}
    for pk, report_id, vector, updated, text, name, summary, original, visibility, sources in rows:
        evidence[pk] = {
            "report_id": str(report_id),
            "original": original,
            "source_revision": _digest([
                sha256(np.asarray(vector, dtype="<f4").tobytes()).hexdigest(),
                updated.isoformat(), text, name, summary, original, visibility, sources,
            ]),
        }
    if set(evidence) != set(embedding_ids):
        raise ValueError("The requested topic members are not all eligible in Core.")
    return evidence


def _plan_member_add(topic, current, report_id, change):
    if change is not None and change.reverted_at is not None:
        raise ValueError("The recorded approval was reverted and cannot be applied again.")
    incoming = public_embeddings().filter(file__pk=report_id).values_list("pk", flat=True).first()
    if incoming is None:
        raise ValueError("The requested report is not eligible in Core.")

    if change is None:
        if DocumentEmbedding.objects.filter(pk=incoming, clusters__isnull=False).exists():
            raise ValueError("The requested report already belongs to a topic.")
        before = current
    else:
        if change.embedding_id != incoming or incoming not in current:
            raise ValueError("The current topic differs from the recorded post-apply state.")
        before = current - {incoming}
    after = before | {incoming}
    if not 2 <= len(before) < MAX_TOPIC_MEMBERS:
        raise ValueError("This operation requires an existing topic of two to nineteen members.")

    evidence = _eligible_evidence(after)
    original = evidence[incoming]["original"]
    if not isinstance(original, str) or not DIGEST.fullmatch(original):
        raise ValueError("The added report requires a verified original content fingerprint.")
    if original in {evidence[member]["original"] for member in before}:
        raise ValueError("The report repeats content already present in the topic.")

    before_digest = _digest(_topic_state(topic, before))
    after_digest = _digest(_topic_state(topic, after))
    retained_evidence_digest = _digest({
        str(member): evidence[member]["source_revision"] for member in before
    })
    checkpoint = _digest({
        "version": "stixify-reviewed-topic-member-v1", "topic_id": str(topic.pk),
        "report_id": str(report_id), "embedding_id": str(incoming),
        "before_digest": before_digest, "after_digest": after_digest,
        "evidence": {str(member): row["source_revision"] for member, row in evidence.items()},
    })
    if change is not None and (
        (change.checkpoint, change.before_digest, change.after_digest, change.retained_evidence_digest)
        != (checkpoint, before_digest, after_digest, retained_evidence_digest)
        or Cluster.members.through.objects.filter(documentembedding_id=incoming)
          .exclude(cluster_id=topic.pk).exists()
    ):
        raise ValueError("The current topic differs from the recorded post-apply state.")
    return MemberPlan(
        checkpoint, before_digest, after_digest, retained_evidence_digest, incoming,
        tuple(sorted(after)), tuple(sorted(row["report_id"] for row in evidence.values())),
        len(after), change is None,
    )


def _plan_member_revert(topic, current, change):
    if change is None:
        raise ValueError("Revert requires an exact applied membership change.")
    incoming = change.embedding_id
    if change.reverted_at is None:
        if incoming not in current or _digest(_topic_state(topic, current)) != change.after_digest:
            raise ValueError("The current topic differs from the recorded post-apply state.")
        before = current - {incoming}
    else:
        before = current
    if incoming in before or _digest(_topic_state(topic, before)) != change.before_digest:
        raise ValueError("The current topic differs from the recorded pre-apply state.")
    retained = _eligible_evidence(before)
    if change.retained_evidence_digest != _digest({
        str(member): row["source_revision"] for member, row in retained.items()
    }):
        raise ValueError("Retained report evidence changed since the approved addition.")
    return MemberPlan(
        change.checkpoint, change.before_digest, change.after_digest, change.retained_evidence_digest, incoming,
        tuple(sorted(before | {incoming})), tuple(sorted(row["report_id"] for row in retained.values())),
        len(before), change.reverted_at is None,
    )


def _plan(action, topic, report_id, checkpoint):
    current = set(topic.members.values_list("pk", flat=True))
    if not current or not topic.label or topic.public_member_count != len(current):
        raise ValueError("The existing topic membership or public count is inconsistent.")
    change = ReviewedTopicMemberChange.objects.filter(pk=checkpoint).first() if checkpoint else None
    if change is not None and (change.topic_id, change.report_id) != (topic.pk, report_id):
        raise ValueError("The membership change has a different topic or report.")
    if action == "revert":
        return _plan_member_revert(topic, current, change)
    return _plan_member_add(topic, current, report_id, change)


def _get_topic(topic_id, *, lock=False):
    queryset = Cluster.objects.select_for_update() if lock else Cluster.objects
    topic = queryset.filter(pk=topic_id).first()
    if topic is None:
        raise ValueError("The requested topic does not exist.")
    return topic


def review_topic_membership(action, topic_id, report_id, checkpoint=None):
    if action not in ("preview", "apply", "revert"):
        raise ValueError("Unknown reviewed topic membership action.")
    if action == "preview":
        if checkpoint is not None:
            raise ValueError("Preview cannot take an approval checkpoint.")
    elif not settings.REVIEWED_TOPIC_MEMBER_ENABLED or not settings.REQUIRE_TOPIC_REVIEW_CHECKPOINT:
        raise ValueError("Reviewed topic membership publication is disabled.")
    elif not isinstance(checkpoint, str) or not DIGEST.fullmatch(checkpoint):
        raise ValueError("The exact approved membership checkpoint is required.")

    planned = _plan(action, _get_topic(topic_id), report_id, checkpoint)
    if checkpoint is not None and checkpoint != planned.checkpoint:
        raise ValueError("Membership change differs from the exact approved checkpoint.")
    checked_at = monotonic()
    _verify_hosted_members(planned.hosted_report_ids)
    if monotonic() - checked_at > MAX_HOSTED_EVIDENCE_AGE_SECONDS:
        raise ValueError("Hosted visibility evidence expired during verification.")
    status = "preview"
    if action != "preview":
        with transaction.atomic():
            lock_topic_publication()
            topic = _get_topic(topic_id, lock=True)
            list(File.objects.select_for_update().filter(embedding_id__in=planned.embedding_ids)
                 .order_by("pk").values_list("pk", flat=True))
            list(DocumentEmbedding.objects.select_for_update().filter(pk__in=planned.embedding_ids)
                 .order_by("pk").values_list("pk", flat=True))
            actual = _plan(action, topic, report_id, checkpoint)
            if actual.checkpoint != checkpoint or actual.hosted_report_ids != planned.hosted_report_ids:
                raise ValueError("Topic membership changed during hosted verification.")
            if monotonic() - checked_at > MAX_HOSTED_EVIDENCE_AGE_SECONDS:
                raise ValueError("Hosted visibility evidence expired while waiting to publish.")

            if action == "apply":
                status = "already_applied"
                if actual.pending:
                    topic.members.add(actual.embedding_id)
                    ReviewedTopicMemberChange.objects.create(
                        checkpoint=checkpoint, topic_id=topic_id,
                        report_id=report_id, embedding_id=actual.embedding_id,
                        before_digest=actual.before_digest, after_digest=actual.after_digest,
                        retained_evidence_digest=actual.retained_evidence_digest,
                    )
                    status = "applied"
            else:
                status = "already_reverted"
                if actual.pending:
                    topic.members.remove(actual.embedding_id)
                    ReviewedTopicMemberChange.objects.filter(pk=checkpoint).update(reverted_at=timezone.now())
                    status = "reverted"
            if actual.pending:
                topic.public_member_count = actual.new_public_count
                topic.save(update_fields=["public_member_count"])

    return {
        "topic_id": str(topic_id), "report_id": str(report_id), "review_checkpoint": planned.checkpoint,
        "before_digest": planned.before_digest, "after_digest": planned.after_digest,
        "retained_evidence_digest": planned.retained_evidence_digest,
        "public_report_ids": planned.hosted_report_ids, "provider_calls_required": 0, "status": status,
    }
