from uuid import UUID, uuid4

import pytest

from stixify.classifier.evaluation import parse_reviewed_pairs, score_reviewed_pairs
from stixify.web.models import File, Job, JobState, JobType, TLP_Levels


def parse(*rows):
    return parse_reviewed_pairs({
        "schema_version": 1,
        "pairs": [{"left": str(left), "right": str(right), "expected": label} for left, right, label in rows],
    })


def test_reviewed_pairs_reject_duplicate_or_reversed_pairs():
    first, second = uuid4(), uuid4()
    with pytest.raises(ValueError, match="must be unique"):
        parse((first, second, "same_incident"), (second, first, "different_incident"))


@pytest.mark.django_db
def test_topic_scoring_distinguishes_incident_quality_and_visibility(more_files):
    public, second, restricted = (UUID(report.pk) for report in more_files)
    another, unassigned = uuid4(), uuid4()
    File.objects.filter(pk=restricted).update(tlp_level=TLP_Levels.AMBER)
    pairs = parse(
        (public, second, "same_incident"),
        (public, unassigned, "same_incident"),
        (second, another, "different_incident"),
        (public, another, "different_incident"),
        (public, restricted, "restricted_input"),
        (public, uuid4(), "restricted_input"),
    )
    assert score_reviewed_pairs(
        pairs, [public, second, another, unassigned], {0: [public, second, another]},
    ) == {
        "reviewed_pairs": 6,
        "same_incident_grouped": 1, "same_incident_missed": 1,
        "different_incident_merged": 2, "different_incident_separate": 0,
        "restricted_inputs_excluded": 1, "restricted_visibility_failures": 0,
        "not_evaluable": 1,
    }

    result = score_reviewed_pairs(
        pairs, [public, second, another, unassigned, restricted], {0: [public, restricted]},
    )
    assert result["restricted_visibility_failures"] == 1


def test_topic_build_command_passes_reviewed_pairs_to_preview(tmp_path):
    import io
    import json
    from unittest.mock import patch

    from django.core.management import call_command

    first, second = uuid4(), uuid4()
    manifest = tmp_path / "reviewed.json"
    manifest.write_text(json.dumps({
        "schema_version": 1,
        "pairs": [{"left": str(first), "right": str(second), "expected": "same_incident"}],
    }))
    output = io.StringIO()
    with patch("stixify.classifier.tasks.preview_topic_clusters", return_value={"reviewed": True}) as preview:
        call_command("build_clusters", preview=True, evaluation_file=manifest, stdout=output)
    preview.assert_called_once_with(
        reviewed_pairs=[(first, second, "same_incident")], reviewed_selection=None, reviewed_exclusions=[],
    )
    assert json.loads(output.getvalue()) == {"reviewed": True}


@pytest.mark.django_db
def test_reviewed_preview_compares_bounded_fits_on_the_same_public_snapshot():
    from unittest.mock import patch

    import numpy as np

    from stixify.classifier.tasks import preview_topic_clusters

    ids = [uuid4() for _ in range(4)]
    vectors = np.eye(4)
    pairs = parse((ids[0], ids[1], "same_incident"), (ids[0], ids[2], "different_incident"))
    with (
        patch("stixify.classifier.tasks._public_topic_inputs", return_value=(ids, vectors)) as inputs,
        patch("hdbscan.HDBSCAN") as fit,
        patch("stixify.classifier.tasks._label_cluster") as provider,
    ):
        fit.return_value.fit_predict.side_effect = [[-1, -1, 0, 0], [0, 0, 0, 0], [0, 0, 1, 1], [0, 0, 1, 1]]
        result = preview_topic_clusters(min_cluster_size=4, reviewed_pairs=pairs)

    inputs.assert_called_once()
    provider.assert_not_called()
    assert all(call.args[0] is vectors for call in fit.return_value.fit_predict.call_args_list)
    assert all(not call.kwargs["prediction_data"] for call in fit.call_args_list)
    assert result["evaluation"]["same_incident_missed"] == 1
    assert [fit["evaluation"]["same_incident_grouped"] for fit in result["alternative_fits"]] == [1, 1, 1]
    assert [fit["evaluation"]["different_incident_merged"] for fit in result["alternative_fits"]] == [1, 0, 0]
    assert [fit["provider_calls_required"] for fit in result["alternative_fits"]] == [1, 2, 2]
    assert all(fit["eligible_before_label_cap"]["proposed_topics"] == 0 for fit in result["alternative_fits"])
    assert all(fit["support_first_within_label_budget"]["proposed_topics"] == 0 for fit in result["alternative_fits"])


def test_budget_selection_rejects_duplicate_sources_and_prefers_coherent_candidates():
    import numpy as np

    from stixify.classifier.candidates import candidate_scores, select_candidates

    ids = list(range(8))
    groups = {0: [0, 1], 1: [2, 3], 2: [4, 5], 3: [6, 7]}
    vectors = np.asarray([[1, 0], [1, 0], [1, 0], [1, 0], [1, 0], [0, 1], [1, 0], [1, 0]])
    evidence = {
        0: ("same", ["https://www.first.example/a"]),
        1: ("same", ["https://second.example/a"]),
        2: ("unique-2", ["https://www.first.example/b"]),
        3: ("unique-3", ["https://first.example/c"]),
        4: ("unique-4", ["https://first.example/d"]),
        5: ("unique-5", ["https://second.example/d"]),
        6: ("unique-6", ['["https://first.example/e"]']),
        7: ("unique-7", ["https://second.example/e"]),
    }

    scores = candidate_scores(groups, ids, vectors, evidence)
    assert set(scores) == {2, 3}
    assert select_candidates(groups, scores, 2) == {3: [6, 7], 2: [4, 5]}
    assert select_candidates(groups, scores, 1) == {3: [6, 7]}
    assert select_candidates(groups, scores, 0) == {}
    scores[2] = (3, scores[2][1])
    assert select_candidates(groups, scores, 1, prioritize_support=True) == {2: [4, 5]}



def test_source_hosts_normalize_flat_legacy_json_without_counting_invalid_entries():
    from stixify.classifier.candidates import source_hosts

    assert source_hosts([
        "https://www.first.example./report",
        '["https://first.example/other", "https://second.example/report", null, ["https://nested.example/"]]',
        "[invalid",
        "ftp://unsupported.example/report",
        "https://first.example@misleading.example/",
        None,
    ]) == {"first.example", "second.example"}


@pytest.mark.django_db
def test_review_evidence_omits_restricted_pairs_and_expected_labels(more_files):
    from stixify.classifier.evaluation import MAX_REVIEW_SUMMARY_CHARS, public_review_evidence

    first, second, restricted = (UUID(report.pk) for report in more_files)
    File.objects.filter(pk=first).update(
        tlp_level=TLP_Levels.CLEAR, name="First fixture",
        summary="x" * (MAX_REVIEW_SUMMARY_CHARS + 1),
    )
    File.objects.filter(pk=second).update(tlp_level=TLP_Levels.GREEN, name="Second fixture", summary=None)
    File.objects.filter(pk=restricted).update(
        tlp_level=TLP_Levels.AMBER, name="Restricted fixture", summary="Private text",
    )
    reviewed = parse(
        (first, second, "same_incident"),
        (first, restricted, "different_incident"),
        (second, restricted, "restricted_input"),
    )
    Job.objects.create(file_id=first, state=JobState.COMPLETED)
    Job.objects.create(file_id=restricted, state=JobState.COMPLETED)
    second_import = Job.objects.create(file_id=second, state=JobState.PENDING)
    Job.objects.create(file_id=second, state=JobState.COMPLETED, type=JobType.REPROCESS_FILES)
    assert public_review_evidence(reviewed)["pairs"] == []

    Job.objects.filter(pk=second_import.pk).update(state=JobState.COMPLETED)
    result = public_review_evidence(reviewed)
    assert result == {"schema_version": 1, "pairs": [{
        "pair_index": 1,
        "left": {
            "id": str(first), "title": "First fixture",
            "summary_excerpt": "x" * MAX_REVIEW_SUMMARY_CHARS, "summary_truncated": True,
        },
        "right": {
            "id": str(second), "title": "Second fixture",
            "summary_excerpt": "", "summary_truncated": False,
        },
    }]}
    File.objects.filter(pk=second).update(tlp_level=TLP_Levels.RED)
    assert public_review_evidence(reviewed)["pairs"] == []


def test_review_evidence_command_does_not_run_clustering(tmp_path):
    import io
    import json
    from unittest.mock import patch

    from django.core.management import call_command
    from django.core.management.base import CommandError

    manifest = tmp_path / "pairs.json"
    manifest.write_text(json.dumps({
        "schema_version": 1,
        "pairs": [{"left": str(uuid4()), "right": str(uuid4()), "expected": "same_incident"}],
    }))
    with pytest.raises(CommandError, match="requires --preview and --evaluation-file"):
        call_command("build_clusters", preview=True, review_evidence=True)
    with pytest.raises(CommandError, match="requires --preview"):
        call_command("build_clusters", review_evidence=True, evaluation_file=manifest)

    output = io.StringIO()
    with (
        patch("stixify.classifier.tasks.preview_topic_clusters") as preview,
        patch("stixify.classifier.management.commands.build_clusters.public_review_evidence",
              return_value={"schema_version": 1, "pairs": []}) as evidence,
    ):
        call_command("build_clusters", preview=True, review_evidence=True,
                     evaluation_file=manifest, stdout=output)
    preview.assert_not_called()
    evidence.assert_called_once()
    assert json.loads(output.getvalue()) == {"schema_version": 1, "pairs": []}


def test_review_evidence_bounds_number_of_pairs_before_querying():
    from stixify.classifier.evaluation import MAX_REVIEW_PAIRS, public_review_evidence

    with pytest.raises(ValueError, match="Review at most"):
        public_review_evidence([(uuid4(), uuid4(), "same_incident")] * (MAX_REVIEW_PAIRS + 1))


def test_reviewed_shortlist_ranks_omit_restricted_and_unassigned_pairs():
    from stixify.classifier.evaluation import reviewed_shortlist_ranks

    early_left, early_right, later_left, later_right, unassigned = (uuid4() for _ in range(5))
    ranked = {17: [early_left, early_right], 3: [later_left, later_right]}
    pairs = parse(
        (later_left, later_right, "same_incident"),
        (early_left, early_right, "different_incident"),
        (later_left, unassigned, "same_incident"),
        (early_left, later_left, "different_incident"),
        (early_right, unassigned, "restricted_input"),
    )
    assert reviewed_shortlist_ranks(pairs, ranked) == {
        "same_incident": [2],
        "different_incident": [1],
        "pair_call_positions": [
            {"pair_index": 1, "position": 2},
            {"pair_index": 2, "position": 1},
        ],
    }


def test_edition_guard_only_abstains_for_conflicting_years_of_the_same_series():
    from stixify.classifier.candidates import exclude_conflicting_editions

    groups = {10: [1, 2], 20: [3, 4], 30: [5, 6], 40: [7, 8], 50: [9, 10]}
    titles = {
        1: "Regional Digital Threat Assessment 2025.pdf",
        2: "Regional Digital Threat Assessment: 2026",
        3: "Local Security Review 2026",
        4: "Local Security Review 2026.md",
        5: "Incident Response Update December 2025",
        6: "Incident Response Update January 2026",
        7: "Different Sector Assessment 2025",
        8: "Other Sector Assessment 2026",
        9: "Long Run Threat Outlook 2026",
    }
    assert list(exclude_conflicting_editions(groups, titles)) == [20, 30, 40, 50]


def test_phrase_ranking_prioritizes_distinct_reports_with_uncommon_shared_evidence():
    from stixify.classifier.candidates import phrase_vectors, rank_by_shared_phrases

    texts = {
        1: "Security update. Cedar ferry terminal outage",
        2: "Security update. Cedar ferry terminal restored",
        3: "Security update. Lakeside election operations",
        4: "Security update. Morning railway briefing",
        5: "Security update. Cedar ferry terminal outage",
    }
    evidence = {doc_id: (f"original-{doc_id}", []) for doc_id in texts}
    evidence[5] = evidence[1]
    groups = {10: [3, 4], 20: [1, 5], 30: [1, 2]}
    vectors = phrase_vectors(texts)

    assert list(rank_by_shared_phrases(groups, vectors, evidence)) == [30, 10, 20]


def test_interleaved_ranking_uses_both_signals_without_spending_twice_on_a_candidate():
    from stixify.classifier.candidates import interleave_candidate_rankings

    candidates = {1: [10, 11], 2: [12, 13], 3: [14, 15], 4: [16, 17], 5: [18, 19]}
    by_support = {key: candidates[key] for key in (1, 2, 3, 4, 5)}
    by_phrase = {key: candidates[key] for key in (1, 5, 4, 3, 2)}

    combined = interleave_candidate_rankings(by_support, by_phrase)
    assert list(combined) == [1, 2, 5, 3, 4]
    assert list(combined)[:3] == [1, 2, 5]
    assert combined == candidates


def test_topic_labeler_uses_configured_model(settings, monkeypatch):
    from unittest.mock import Mock
    from stixify.classifier import tasks

    settings.CLASSIFIER_LABEL_MODEL = "topic-test-model"
    client = Mock()
    create = client.chat.completions.create
    create.return_value.choices = [Mock(message=Mock(content="Example topic\nExample description."))]
    monkeypatch.setattr(tasks, "_openai_client", lambda: client)

    assert tasks._label_cluster(["Example excerpt"]) == {
        "label": "Example topic",
        "description": "Example description.",
    }
    assert create.call_args.kwargs["model"] == "topic-test-model"
    assert create.call_args.kwargs["messages"] == [
        {"role": "system", "content": tasks.TOPIC_LABEL_INSTRUCTIONS},
        {"role": "user", "content": '["Example excerpt"]'},
    ]


def test_topic_label_checkpoint_changes_with_label_instructions_and_model(settings, monkeypatch):
    from stixify.classifier import tasks

    def checkpoint():
        return tasks._topic_review_checkpoint([1], {2: [1]}, {2: ["Report evidence"]}, 2)

    settings.CLASSIFIER_LABEL_MODEL = "initial-model"
    original = checkpoint()
    settings.CLASSIFIER_LABEL_MODEL = "updated-model"
    updated_model = checkpoint()
    assert updated_model != original
    monkeypatch.setattr(tasks, "TOPIC_LABEL_INSTRUCTIONS", "Updated instructions")
    assert checkpoint() != updated_model


def test_mixed_explicit_apt_subjects_cannot_get_a_single_actor_label(monkeypatch):
    from unittest.mock import Mock
    from stixify.classifier import tasks

    provider = Mock()
    monkeypatch.setattr(tasks, "_openai_client", provider)
    assert tasks._label_cluster([
        "APT41__2019__blog_APT41.pdf | Espionage and cybercrime.",
        "APT41: A Dual Espionage and Cyber Crime Operation | Actor profile.",
        "APT40: Examining a China-Nexus Espionage Actor | Actor profile.",
        "APT43 Report.pdf | Actor profile.",
    ]) == {
        "label": "Mixed actor reports",
        "description": "Report titles identify different actor subjects (APT40, APT41, APT43).",
    }
    provider.assert_not_called()


def test_apt_mentions_and_actor_aliases_do_not_override_the_label_model(monkeypatch):
    from unittest.mock import Mock
    from stixify.classifier import tasks

    client = Mock()
    create = client.chat.completions.create
    create.return_value.choices = [Mock(message=Mock(content="Transparent Tribe\nActor reporting."))]
    monkeypatch.setattr(tasks, "_openai_client", lambda: client)
    assert tasks._label_cluster([
        "APT-36 report | Includes a comparison with APT41.",
        "APT36__2019__report.pdf | APT43 is mentioned in the background.",
        "Transparent Tribe campaign | Analysis of APT36.",
        "APT-C-36 campaign | Vendor-style identifier does not match the numbered APT pattern.",
    ])["label"] == "Transparent Tribe"
    create.assert_called_once()


def test_incremental_clustering_predicts_after_loading_hdbscan_on_demand():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from stixify.classifier import tasks

    embeddings = MagicMock()
    embeddings.count.return_value = 1
    embeddings.__iter__.return_value = iter([SimpleNamespace(embedding=[1.0, 0.0])])
    saved = {"clusterer": object(), "label_to_cluster_id": {}}
    with (
        patch.object(tasks, "Cluster"),
        patch.object(tasks, "_new_public_embeddings", return_value=embeddings),
        patch("hdbscan.approximate_predict", return_value=([-1], [0.0])) as predict,
    ):
        tasks._run_incremental_clustering("unused", saved, workers=1)

    predict.assert_called_once()
    assert predict.call_args.args[0] is saved["clusterer"]
    assert predict.call_args.args[1].tolist() == [[1.0, 0.0]]
