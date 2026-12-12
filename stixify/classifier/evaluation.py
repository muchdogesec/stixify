"""Evaluate a public topic preview against staff-reviewed report pairs."""

from collections import Counter
from uuid import UUID

from stixify.web.models import File, TLP_Levels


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
