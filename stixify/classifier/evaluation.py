"""Evaluate a public topic preview against staff-reviewed report pairs."""

from collections import Counter
from uuid import UUID

from django.db.models import Exists, OuterRef

from stixify.classifier.models import DocumentEmbedding
from stixify.web.models import File, Job, JobState, JobType, TLP_Levels


PAIR_LABELS = {"same_incident", "different_incident", "restricted_input"}


def parse_reviewed_pairs(payload):
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ValueError("Unsupported topic evaluation schema")
    rows = payload.get("pairs")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Provide at least one reviewed report pair")

    pairs = []
    seen = set()
    for row in rows:
        expected = row.get("expected") if isinstance(row, dict) else None
        if not isinstance(expected, str) or expected not in PAIR_LABELS:
            raise ValueError("Every pair must use a supported expected outcome")
        try:
            left = UUID(row["left"])
            right = UUID(row["right"])
        except (KeyError, TypeError, AttributeError, ValueError):
            raise ValueError("Each reviewed pair must contain two report UUIDs") from None
        key = frozenset((left, right))
        if len(key) != 2 or key in seen:
            raise ValueError("Reviewed report pairs must be unique and cannot match themselves")
        seen.add(key)
        pairs.append((left, right, expected))
    return pairs


def score_reviewed_pairs(pairs, public_embeddings, groups):
    public_ids = set(public_embeddings)
    assigned = {file_id: label for label, members in groups.items() for file_id in members}
    right_ids = [right for _, right, label in pairs if label == "restricted_input"]
    restricted = set(
        File.objects.filter(pk__in=right_ids)
        .exclude(tlp_level__in=(TLP_Levels.CLEAR, TLP_Levels.GREEN))
        .values_list("pk", flat=True)
    )
    outcomes = Counter()
    for left, right, expected in pairs:
        if expected == "restricted_input":
            if left not in public_ids or right not in restricted:
                outcomes["not_evaluable"] += 1
            elif right in public_ids or right in assigned:
                outcomes["restricted_visibility_failures"] += 1
            else:
                outcomes["restricted_inputs_excluded"] += 1
            continue

        if left not in public_ids or right not in public_ids:
            outcomes["not_evaluable"] += 1
            continue
        grouped = left in assigned and assigned[left] == assigned.get(right)
        outcomes[{
            ("same_incident", True): "same_incident_grouped",
            ("same_incident", False): "same_incident_missed",
            ("different_incident", True): "different_incident_merged",
            ("different_incident", False): "different_incident_separate",
        }[(expected, grouped)]] += 1

    return {
        "reviewed_pairs": len(pairs),
        **{
            key: outcomes[key]
            for key in (
                "same_incident_grouped", "same_incident_missed", "different_incident_merged",
                "different_incident_separate", "restricted_inputs_excluded",
                "restricted_visibility_failures", "not_evaluable",
            )
        },
    }


def reviewed_shortlist_ranks(pairs, ranked_groups):
    """Return the call position of each grouped public pair without report IDs."""
    position = {
        report_id: rank
        for rank, members in enumerate(ranked_groups.values(), start=1)
        for report_id in members
    }
    ranks = {"same_incident": [], "different_incident": []}
    pair_call_positions = []
    for pair_index, (left, right, expected) in enumerate(pairs, start=1):
        if expected not in ranks:
            continue
        left_rank = position.get(left)
        if left_rank is not None and left_rank == position.get(right):
            ranks[expected].append(left_rank)
            pair_call_positions.append({"pair_index": pair_index, "position": left_rank})
    return {
        **{expected: sorted(positions) for expected, positions in ranks.items()},
        "pair_call_positions": pair_call_positions,
    }


def completed_original_import(file_ref):
    return Job.objects.filter(
        file_id=OuterRef(file_ref), type=JobType.IMPORT_FILE, state=JobState.COMPLETED,
    )


def public_embeddings():
    return DocumentEmbedding.objects.filter(
        Exists(completed_original_import("file__pk")),
        embedding__isnull=False, file__tlp_level__in=(TLP_Levels.CLEAR, TLP_Levels.GREEN),
        file__obstracts_post_id__isnull=True,
    )


def public_input_eligibility(input_ids):
    """Count eligibility discrepancies without exposing report identifiers or text."""
    linked = DocumentEmbedding.objects.filter(file__isnull=False, embedding__isnull=False)
    nonpublic = linked.exclude(file__tlp_level__in=(TLP_Levels.CLEAR, TLP_Levels.GREEN))
    completed_import = completed_original_import("file__pk")
    return {
        "nonpublic_embeddings": nonpublic.count(),
        "nonpublic_in_snapshot": nonpublic.filter(pk__in=input_ids).count(),
        "snapshot_without_completed_import": linked.filter(pk__in=input_ids).filter(~Exists(completed_import)).count(),
    }


MAX_REVIEW_PAIRS = 50
MAX_REVIEW_SUMMARY_CHARS = 1200


def public_review_evidence(pairs):
    """Export bounded, label-blind evidence for the public pairs a reviewer supplied."""
    if len(pairs) > MAX_REVIEW_PAIRS:
        raise ValueError(f"Review at most {MAX_REVIEW_PAIRS} pairs at a time")

    candidates = {pk for left, right, label in pairs
                  if label != "restricted_input" for pk in (left, right)}
    published_import = completed_original_import("pk")
    rows = File.objects.filter(
        Exists(published_import),
        pk__in=candidates,
        tlp_level__in=(TLP_Levels.CLEAR, TLP_Levels.GREEN),
    ).values_list("pk", "name", "summary")
    public = {
        pk: {
            "id": str(pk),
            "title": title,
            "summary_excerpt": (summary or "")[:MAX_REVIEW_SUMMARY_CHARS],
            "summary_truncated": len(summary or "") > MAX_REVIEW_SUMMARY_CHARS,
        }
        for pk, title, summary in rows
    }
    return {
        "schema_version": 1,
        "pairs": [
            {"pair_index": index, "left": public[left], "right": public[right]}
            for index, (left, right, label) in enumerate(pairs, start=1)
            if label != "restricted_input" and left in public and right in public
        ],
    }
