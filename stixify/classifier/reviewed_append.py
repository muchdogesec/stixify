"""Review and append one disjoint public topic without replacing the catalogue."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from time import monotonic
from uuid import NAMESPACE_URL, uuid5

import numpy as np
import requests
from django.conf import settings
from django.db import transaction
from django.db.models.functions import Substr

from stixify.web.models import File

from . import tasks
from .evaluation import public_embeddings
from .models import Cluster, DocumentEmbedding
from .publication import lock_topic_publication, topic_catalogue_snapshot


HOSTED_REPORT_STATISTICS_API = "https://app.stixify.com/api/stixify_api/public/report-statistics/"
MAX_APPEND_MEMBERS = 20
MAX_HOSTED_EVIDENCE_AGE_SECONDS = 60
MAX_HOSTED_RESPONSE_BYTES = 16 * 1024


def _digest(payload):
    return sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _check_hosted_member(report_id):
    # This exact-ID read requires a completed CLEAR/GREEN hosted report.
    # The public report detail route may hydrate and write legacy metadata.
    try:
        with requests.Session() as session:
            session.trust_env = False  # No proxy credentials or netrc for this anonymous check.
            with session.get(
                f"{HOSTED_REPORT_STATISTICS_API}{report_id}/",
                headers={"Accept": "application/json", "Cache-Control": "no-cache"},
                allow_redirects=False,
                timeout=(3, 5),
                stream=True,
            ) as response:
                if response.status_code != 200:
                    raise ValueError
                payload = bytearray()
                for chunk in response.iter_content(chunk_size=4096):
                    payload.extend(chunk)
                    if len(payload) > MAX_HOSTED_RESPONSE_BYTES:
                        raise ValueError
                row = json.loads(payload)
    except (requests.RequestException, ValueError):
        raise ValueError("Hosted public report visibility could not be verified.") from None
    if not isinstance(row, dict) or row.get("report") != report_id:
        raise ValueError("Hosted public report visibility could not be verified.")


def _verify_hosted_members(report_ids):
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(_check_hosted_member, report_ids))


def _candidate_members(embedding_ids):
    rows = list(public_embeddings().filter(pk__in=embedding_ids).order_by("pk").values_list(
        "pk", "file__pk", "updated_at", "text", "file__name", "file__summary",
        "file__original_sha256", "file__tlp_level", "file__sources",
    ))
    if len(rows) != len(embedding_ids):
        raise ValueError("Reviewed topic members are no longer eligible in Core.")
    if len(tasks._numbered_apt_title_subjects([text for _, _, _, text, *_ in rows])) > 1:
        raise ValueError("An append candidate cannot contain mixed numbered actor titles.")
    return [
        {
            "embedding_id": str(identifier), "report_id": str(report_id),
            "embedding_updated": updated.isoformat(),
            "evidence_digest": _digest([text, name, summary, original_digest, visibility, sources]),
        }
        for identifier, report_id, updated, text, name, summary, original_digest, visibility, sources in rows
    ]


def _ranking_inputs():
    """Capture exact vectors and metadata used by the ranked shortlist."""
    rows = list(public_embeddings().order_by("pk").annotate(
        summary_excerpt=Substr("file__summary", 1, 1200),
    ).values_list(
        "pk", "embedding", "updated_at", "file__pk", "file__original_sha256",
        "file__sources", "file__name", "summary_excerpt",
    ))
    ids, vectors, revisions = [], [], []
    for pk, vector, updated, report_id, original, sources, name, excerpt in rows:
        ids.append(pk)
        vectors.append(vector)
        revisions.append([
            str(pk), sha256(np.asarray(vector, dtype="<f4").tobytes()).hexdigest(),
            updated.isoformat(), str(report_id), original, sources, name, excerpt,
        ])
    return ids, np.asarray(vectors, dtype=float), _digest(revisions)


def _append_checkpoint(candidate, members, ranking_revision, catalogue):
    return _digest({
        "version": "stixify-reviewed-topic-append-v1",
        "candidate": candidate, "members": members,
        "ranking_revision": ranking_revision, "catalogue": catalogue,
    })


def reviewed_topic_append(
    *, candidate_number, label, description, reviewed_selection, reviewed_exclusions=(),
    review_checkpoint=None,
):
    if not 1 <= candidate_number <= settings.CLASSIFIER_MAX_LABEL_CALLS:
        raise ValueError("Append candidate must be in the bounded reviewed shortlist.")
    if reviewed_selection not in ("eom", "leaf"):
        raise ValueError("Topic append requires a reviewed selection.")
    if (
        not isinstance(label, str) or not label.strip() or len(label) > 255 or not label.isprintable()
        or not isinstance(description, str) or len(description) > 1024
        or (description and not description.isprintable())
    ):
        raise ValueError("Review a nonempty topic label and bounded single-line description.")
    if review_checkpoint is not None and (
        not settings.REVIEWED_TOPIC_APPEND_ENABLED or not settings.REQUIRE_TOPIC_REVIEW_CHECKPOINT
    ):
        raise ValueError("Reviewed topic append publication is disabled.")

    ids, vectors, ranking_revision = _ranking_inputs()
    _, groups = tasks._fit_reviewed_shortlist(ids, vectors, reviewed_selection, prediction_data=False)
    groups = tasks._exclude_reviewed_reports(groups, reviewed_exclusions, min_group_size=2)
    if _ranking_inputs()[2] != ranking_revision:
        raise ValueError("Public ranking inputs changed during selection. Run the preview again.")
    if candidate_number > len(groups):
        raise ValueError("The exact ranked topic candidate is unavailable.")
    embedding_ids = list(groups.values())[candidate_number - 1]
    if not 2 <= len(embedding_ids) <= MAX_APPEND_MEMBERS:
        raise ValueError("Review one topic with two to twenty members.")

    candidate = {
        "candidate_number": candidate_number, "reviewed_selection": reviewed_selection,
        "reviewed_exclusions": sorted(map(str, reviewed_exclusions)),
        "shortlist_limit": settings.CLASSIFIER_MAX_LABEL_CALLS,
        "label": label, "description": description,
    }
    topic_id = (
        uuid5(NAMESPACE_URL, f"dogesec:stixify:reviewed-topic-append:{review_checkpoint}")
        if review_checkpoint else None
    )
    catalogue = topic_catalogue_snapshot(exclude_topic_id=topic_id)
    proposed_embedding_ids = set(map(str, embedding_ids))
    if any(proposed_embedding_ids.intersection(topic["members"]) for topic in catalogue.values()):
        raise ValueError("An append candidate must be disjoint from the current topic catalogue.")
    if any(label.strip().casefold() == topic["label"].strip().casefold() for topic in catalogue.values()):
        raise ValueError("The reviewed label already exists in the topic catalogue.")
    members = _candidate_members(embedding_ids)
    checkpoint = _append_checkpoint(candidate, members, ranking_revision, catalogue)
    if review_checkpoint is not None and review_checkpoint != checkpoint:
        raise ValueError("Topic append differs from the approved checkpoint. Run the preview again.")
    report_ids = sorted(member["report_id"] for member in members)
    hosted_checked_after = monotonic()
    _verify_hosted_members(report_ids)

    result = {
        **candidate,
        "review_checkpoint": checkpoint, "candidate_report_ids": report_ids,
        "provider_calls_required": 0, "status": "preview",
    }
    if review_checkpoint is None:
        return result

    with transaction.atomic():
        lock_topic_publication()
        list(File.objects.select_for_update().filter(embedding_id__in=embedding_ids)
             .order_by("pk").values_list("pk", flat=True))
        list(DocumentEmbedding.objects.select_for_update().filter(pk__in=embedding_ids)
             .order_by("pk").values_list("pk", flat=True))
        actual_catalogue = topic_catalogue_snapshot(exclude_topic_id=topic_id)
        if review_checkpoint != _append_checkpoint(
            candidate, _candidate_members(embedding_ids), _ranking_inputs()[2], actual_catalogue,
        ):
            raise ValueError("Public topic inputs changed during verification. Run the preview again.")
        if monotonic() - hosted_checked_after > MAX_HOSTED_EVIDENCE_AGE_SECONDS:
            raise ValueError("Hosted visibility evidence expired while waiting to publish.")
        existing = Cluster.objects.filter(pk=topic_id).first()
        if existing is not None:
            if (
                existing.label != label or existing.description != description
                or existing.public_member_count != len(embedding_ids)
                or set(existing.members.values_list("pk", flat=True)) != set(embedding_ids)
            ):
                raise ValueError("An existing topic conflicts with the approved append.")
            return {**result, "status": "already_published", "topic_id": str(topic_id)}
        topic = Cluster.objects.create(
            pk=topic_id, label=label, description=description, public_member_count=len(embedding_ids),
        )
        topic.members.add(*embedding_ids)
    return {**result, "status": "published", "topic_id": str(topic_id)}
