from concurrent.futures import ThreadPoolExecutor
from io import StringIO
import json
from threading import Barrier
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections

from stixify.classifier import reviewed_append, tasks
from stixify.classifier.models import Cluster, DocumentEmbedding, published_topics
from stixify.classifier.publication import topic_catalogue_snapshot
from stixify.web.models import File, Job, JobState, JobType, TLP_Levels


@pytest.fixture
def append_case(stixifier_profile, identity, settings, monkeypatch):
    settings.CLASSIFIER_MAX_LABEL_CALLS = 25
    settings.REVIEWED_TOPIC_APPEND_ENABLED = True
    settings.REQUIRE_TOPIC_REVIEW_CHECKPOINT = True

    reports = []
    for index in range(4):
        embedding = DocumentEmbedding.objects.create(text=f"Example report {index}", embedding=[1] * 512)
        report = File.objects.create(
            id=uuid4(), profile=stixifier_profile, identity=identity, mode="md",
            name=f"Example report {index}", embedding=embedding, tlp_level=TLP_Levels.CLEAR,
        )
        Job.objects.create(file=report, type=JobType.IMPORT_FILE, state=JobState.COMPLETED)
        reports.append(report)

    old = Cluster.objects.create(label="Existing", description="Existing text", public_member_count=2)
    old.members.add(*(report.embedding_id for report in reports[:2]))
    selected = [report.embedding_id for report in reports[2:]]
    monkeypatch.setattr(tasks, "_fit_reviewed_shortlist", lambda *a, **kw: (object(), {1: selected}))
    hosted = Mock()
    monkeypatch.setattr(reviewed_append, "_verify_hosted_members", hosted)
    provider = Mock(side_effect=AssertionError("Reviewed append must not call a label provider."))
    monkeypatch.setattr(tasks, "_label_cluster", provider)
    return reports, old, hosted


def invoke(*, preview=False, checkpoint=None, label="Reviewed topic"):
    output = StringIO()
    call_command(
        "build_clusters", preview=preview, reviewed_selection="eom", append_candidate=1,
        append_label=label, append_description="Curator reviewed text",
        review_checkpoint=checkpoint, stdout=output,
    )
    return json.loads(output.getvalue())


@pytest.mark.django_db
def test_preview_append_and_exact_retry_preserve_existing_topic(append_case, tmp_path, settings):
    reports, old, hosted = append_case
    settings.CLASSIFIER_MODEL_PATH = str(tmp_path / "classifier")
    saved_model = tmp_path / "classifier.public-v1"
    saved_model.write_bytes(b"existing reviewed model")
    old_snapshot = topic_catalogue_snapshot()
    preview = invoke(preview=True)
    assert preview["candidate_report_ids"] == sorted(str(r.pk) for r in reports[2:])
    assert preview["provider_calls_required"] == 0
    assert topic_catalogue_snapshot() == old_snapshot

    result = invoke(checkpoint=preview["review_checkpoint"])
    assert result["status"] == "published"
    appended = published_topics().get(pk=result["topic_id"])
    assert set(appended.members.values_list("pk", flat=True)) == {r.embedding_id for r in reports[2:]}
    assert topic_catalogue_snapshot()[str(old.pk)] == old_snapshot[str(old.pk)]
    assert saved_model.read_bytes() == b"existing reviewed model"
    assert invoke(checkpoint=preview["review_checkpoint"])["status"] == "already_published"
    assert Cluster.objects.count() == 2
    assert hosted.call_count == 3


@pytest.mark.django_db
def test_held_publish_disabled_or_changed_review_inputs(append_case, settings):
    preview = invoke(preview=True)
    checkpoint = preview["review_checkpoint"]
    settings.REVIEWED_TOPIC_APPEND_ENABLED = False
    with pytest.raises(CommandError, match="publication is disabled"):
        invoke(checkpoint=checkpoint)

    settings.REVIEWED_TOPIC_APPEND_ENABLED = True
    with pytest.raises(CommandError, match="differs from the approved checkpoint"):
        invoke(checkpoint=checkpoint, label="Different label")
    assert Cluster.objects.count() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("changed_input", ("vector", "source"))
def test_nonselected_ranking_revision_invalidates_the_approved_checkpoint(append_case, changed_input):
    reports, old, hosted = append_case
    preview = invoke(preview=True)
    hosted.reset_mock()
    if changed_input == "vector":
        DocumentEmbedding.objects.filter(pk=reports[0].embedding_id).update(embedding=[2] * 512)
    else:
        File.objects.filter(pk=reports[0].pk).update(sources=["https://example.com/changed"])
    with pytest.raises(CommandError, match="differs from the approved checkpoint"):
        invoke(checkpoint=preview["review_checkpoint"])
    hosted.assert_not_called()
    assert list(Cluster.objects.values_list("pk", flat=True)) == [old.pk]


@pytest.mark.django_db
def test_hosted_visibility_expires_while_waiting_for_the_publication_lock(append_case, monkeypatch):
    _, old, _ = append_case
    preview = invoke(preview=True)
    clock = {"duration": 0}
    real_lock = reviewed_append.lock_topic_publication

    def lock_after_deadline():
        real_lock()
        clock["duration"] = reviewed_append.MAX_HOSTED_EVIDENCE_AGE_SECONDS + 1

    monkeypatch.setattr(reviewed_append, "monotonic", lambda: clock["duration"])
    monkeypatch.setattr(reviewed_append, "lock_topic_publication", lock_after_deadline)
    with pytest.raises(CommandError, match="Hosted visibility evidence expired"):
        invoke(checkpoint=preview["review_checkpoint"])
    assert list(Cluster.objects.values_list("pk", flat=True)) == [old.pk]


@pytest.mark.django_db
@pytest.mark.parametrize("drift", ("catalogue", "tlp"))
def test_state_changed_during_hosted_verification_leaves_no_append(append_case, drift):
    reports, old, hosted = append_case
    preview = invoke(preview=True)

    def change_during_verification(_):
        if drift == "catalogue":
            Cluster.objects.filter(pk=old.pk).update(label="New current label")
        else:
            File.objects.filter(pk=reports[-1].pk).update(tlp_level=TLP_Levels.RED)

    hosted.side_effect = change_during_verification
    with pytest.raises(CommandError, match="changed during verification|no longer eligible in Core"):
        invoke(checkpoint=preview["review_checkpoint"])
    assert list(Cluster.objects.values_list("pk", flat=True)) == [old.pk]
    assert old.members.count() == 2


@pytest.mark.django_db
def test_append_refuses_missing_hosted_visibility_or_membership_overlap(append_case):
    reports, old, hosted = append_case
    hosted.side_effect = ValueError("Hosted public report visibility could not be verified.")
    with pytest.raises(CommandError, match="Hosted public report visibility"):
        invoke(preview=True)
    hosted.reset_mock(side_effect=True)
    old.members.add(reports[-1].embedding_id)
    with pytest.raises(CommandError, match="must be disjoint"):
        invoke(preview=True)
    hosted.assert_not_called()


@pytest.mark.django_db
def test_append_creation_failure_rolls_back_catalogue(append_case, monkeypatch):
    preview = invoke(preview=True)
    before = topic_catalogue_snapshot()
    failure = Mock(side_effect=RuntimeError("Mocked relationship write failed."))
    monkeypatch.setattr(Cluster.members.related_manager_cls, "add", failure)
    with pytest.raises(CommandError, match="relationship write failed"):
        invoke(checkpoint=preview["review_checkpoint"])
    assert topic_catalogue_snapshot() == before


@pytest.mark.django_db
def test_full_rebuild_refuses_to_replace_a_topic_appended_during_labeling(append_case, monkeypatch):
    _, old, _ = append_case
    planned = invoke(preview=True)
    checkpoint = tasks.preview_topic_clusters(reviewed_selection="eom")["review_checkpoint"]

    def label_during_append(samples, workers, should_cancel):
        invoke(checkpoint=planned["review_checkpoint"])
        return {identifier: ("Unused replacement", "") for identifier in samples}

    monkeypatch.setattr(tasks, "_label_samples", label_during_append)
    with pytest.raises(RuntimeError, match="Topic catalogue changed during labeling"):
        tasks.run_clustering(
            force=True, workers=1, reviewed_selection="eom", review_checkpoint=checkpoint,
        )
    assert set(Cluster.objects.values_list("label", flat=True)) == {"Existing", "Reviewed topic"}
    assert old.members.count() == 2

    untouched_label_provider = Mock(side_effect=AssertionError("An old checkpoint cannot spend a label call."))
    monkeypatch.setattr(tasks, "_label_samples", untouched_label_provider)
    with pytest.raises(RuntimeError, match="Public topic candidates changed after review"):
        tasks.run_clustering(
            force=True, workers=1, reviewed_selection="eom", review_checkpoint=checkpoint,
        )
    untouched_label_provider.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_concurrent_exact_appends_create_one_group(append_case):
    _, old, hosted = append_case
    preview = invoke(preview=True)
    rendezvous = Barrier(2, timeout=10)
    hosted.side_effect = lambda _: rendezvous.wait()

    def publish():
        try:
            return invoke(checkpoint=preview["review_checkpoint"])
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = list(executor.map(lambda _: publish(), range(2)))
    assert {first["status"], second["status"]} == {"published", "already_published"}
    assert first["topic_id"] == second["topic_id"]
    assert Cluster.objects.count() == 2
    assert old.members.count() == 2


def test_hosted_verifier_requires_exact_public_report_and_disallows_redirects(monkeypatch):
    identifier = str(uuid4())
    response = Mock(status_code=200)
    session = MagicMock()
    get_session = session.return_value.__enter__.return_value
    get_session.get.return_value.__enter__.return_value = response
    monkeypatch.setattr(reviewed_append.requests, "Session", session)
    public = {"id": 1, "report": identifier}
    response.iter_content.return_value = [json.dumps(public).encode()]
    reviewed_append._check_hosted_member(identifier)
    assert get_session.trust_env is False
    get_session.get.assert_called_once_with(
        f"{reviewed_append.HOSTED_REPORT_STATISTICS_API}{identifier}/",
        headers={"Accept": "application/json", "Cache-Control": "no-cache"},
        allow_redirects=False, timeout=(3, 5), stream=True,
    )
    for status, payload in (
        (302, public), (404, public), (503, public), (200, {"id": identifier}),
        (200, {**public, "report": str(uuid4())}),
    ):
        response.status_code = status
        response.iter_content.return_value = [json.dumps(payload).encode()]
        with pytest.raises(ValueError, match="Hosted public report visibility"):
            reviewed_append._check_hosted_member(identifier)
    response.status_code = 200
    response.iter_content.return_value = [b" " * (reviewed_append.MAX_HOSTED_RESPONSE_BYTES + 1)]
    with pytest.raises(ValueError, match="Hosted public report visibility"):
        reviewed_append._check_hosted_member(identifier)


def test_reviewed_incremental_writer_fails_before_accessing_data(settings):
    settings.REQUIRE_TOPIC_REVIEW_CHECKPOINT = True
    with pytest.raises(ValueError, match="Reviewed topics require a new preview"):
        tasks._run_incremental_clustering("unused", {}, 1)
