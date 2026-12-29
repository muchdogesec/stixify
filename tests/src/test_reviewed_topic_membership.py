from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import StringIO
import json
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections

from stixify.classifier import reviewed_membership, tasks
from stixify.classifier.models import Cluster, DocumentEmbedding, ReviewedTopicMemberChange, TopicContinuation, published_topics
from stixify.classifier.publication import topic_catalogue_snapshot
from stixify.web.models import File, Job, JobState, JobType, TLP_Levels


@pytest.fixture
def member_case(stixifier_profile, identity, settings, monkeypatch):
    settings.REVIEWED_TOPIC_MEMBER_ENABLED = True
    settings.REQUIRE_TOPIC_REVIEW_CHECKPOINT = True
    reports = []
    for index in range(6):
        embedding = DocumentEmbedding.objects.create(text=f"Example {index}", embedding=[1] * 512)
        report = File.objects.create(
            id=uuid4(), profile=stixifier_profile, identity=identity, mode="md",
            name=f"Example {index}", embedding=embedding, tlp_level=TLP_Levels.CLEAR,
            original_sha256=sha256(str(index).encode()).hexdigest(),
        )
        Job.objects.create(file=report, type=JobType.IMPORT_FILE, state=JobState.COMPLETED)
        reports.append(report)
    topic = Cluster.objects.create(label="Reviewed topic", description="Original wording", public_member_count=2)
    topic.members.add(*(report.embedding_id for report in reports[:2]))
    other = Cluster.objects.create(label="Other topic", description="Existing wording", public_member_count=2)
    other.members.add(*(report.embedding_id for report in reports[2:4]))
    previous = TopicContinuation.objects.create(previous_topic_id=uuid4(), next_topic_id=topic.pk)
    host = Mock()
    monkeypatch.setattr(reviewed_membership, "_verify_hosted_members", host)
    monkeypatch.setattr(tasks, "_label_cluster", Mock(side_effect=AssertionError("No provider allowed")))
    return topic, other, previous, reports, host


def invoke(action, topic, report, checkpoint=None):
    output = StringIO()
    call_command(
        "review_topic_membership", action, str(topic.pk), str(report.pk),
        review_checkpoint=checkpoint, stdout=output,
    )
    return json.loads(output.getvalue())


@pytest.mark.django_db
def test_preview_apply_and_revert_keep_stable_topic_and_audit(member_case, settings, tmp_path):
    topic, other, previous, reports, host = member_case
    settings.CLASSIFIER_MODEL_PATH = str(tmp_path / "classifier")
    model = tmp_path / "classifier.public-v1"
    model.write_bytes(b"existing reviewed model")
    original = topic_catalogue_snapshot()
    plan = invoke("preview", topic, reports[4])
    assert plan["status"] == "preview"
    assert plan["topic_id"] == str(topic.pk)
    assert plan["provider_calls_required"] == 0
    assert ReviewedTopicMemberChange.objects.count() == 0
    assert topic_catalogue_snapshot() == original

    checkpoint = plan["review_checkpoint"]
    applied = invoke("apply", topic, reports[4], checkpoint)
    assert applied["status"] == "applied"
    current = published_topics().get(pk=topic.pk)
    assert current.files_count == 3
    assert current.label == topic.label and current.description == topic.description
    assert set(current.members.values_list("pk", flat=True)) == {r.embedding_id for r in reports[:2] + reports[4:5]}
    assert invoke("apply", topic, reports[4], checkpoint)["status"] == "already_applied"

    # A later TLP change can hide the group. The inverse uses the stored exact
    # state and verifies only members that would remain public after removal.
    File.objects.filter(pk=reports[4].pk).update(tlp_level=TLP_Levels.RED)
    assert not published_topics().filter(pk=topic.pk).exists()
    restored = invoke("revert", topic, reports[4], checkpoint)
    assert restored["status"] == "reverted"
    host.assert_called_with(tuple(sorted(str(report.pk) for report in reports[:2])))
    assert invoke("revert", topic, reports[4], checkpoint)["status"] == "already_reverted"
    assert topic_catalogue_snapshot() == original
    assert published_topics().filter(pk=topic.pk, files_count=2).exists()
    assert TopicContinuation.objects.filter(pk=previous.pk, next_topic_id=topic.pk).exists()
    assert model.read_bytes() == b"existing reviewed model"
    audit = ReviewedTopicMemberChange.objects.get(pk=checkpoint)
    assert audit.embedding_id == reports[4].embedding_id
    assert audit.before_digest == plan["before_digest"] and audit.after_digest == plan["after_digest"]
    assert audit.applied_at <= audit.reverted_at

    File.objects.filter(pk=reports[4].pk).update(tlp_level=TLP_Levels.CLEAR)
    with pytest.raises(CommandError, match="cannot be applied again"):
        invoke("apply", topic, reports[4], checkpoint)
    assert topic_catalogue_snapshot() == original


@pytest.mark.django_db
@pytest.mark.parametrize("changed", ("report", "topic", "vectors", "label", "members", "disabled"))
def test_apply_denies_mismatched_review_or_disabled_publication(member_case, settings, changed):
    topic, other, _, reports, _ = member_case
    incoming = reports[4]
    checkpoint = invoke("preview", topic, incoming)["review_checkpoint"]
    if changed == "report":
        incoming = reports[5]
    elif changed == "topic":
        topic = other
    elif changed == "vectors":
        DocumentEmbedding.objects.filter(pk=incoming.embedding_id).update(embedding=[2] * 512)
    elif changed == "label":
        Cluster.objects.filter(pk=topic.pk).update(label="Changed label")
    elif changed == "members":
        topic.members.add(reports[5].embedding_id)
        Cluster.objects.filter(pk=topic.pk).update(public_member_count=3)
    else:
        settings.REVIEWED_TOPIC_MEMBER_ENABLED = False
    original = topic_catalogue_snapshot()
    with pytest.raises(CommandError, match="differs from the exact approved checkpoint|publication is disabled"):
        invoke("apply", topic, incoming, checkpoint)
    assert topic_catalogue_snapshot() == original
    assert ReviewedTopicMemberChange.objects.count() == 0


@pytest.mark.django_db
def test_preview_refuses_assigned_restricted_repeated_or_obstracts_content(member_case):
    topic, _, _, reports, host = member_case
    with pytest.raises(CommandError, match="already belongs"):
        invoke("preview", topic, reports[2])
    File.objects.filter(pk=reports[4].pk).update(tlp_level=TLP_Levels.RED)
    with pytest.raises(CommandError, match="not eligible in Core"):
        invoke("preview", topic, reports[4])
    File.objects.filter(pk=reports[4].pk).update(
        tlp_level=TLP_Levels.CLEAR, original_sha256=reports[0].original_sha256,
    )
    with pytest.raises(CommandError, match="repeats content already present"):
        invoke("preview", topic, reports[4])
    File.objects.filter(pk=reports[4].pk).update(
        original_sha256=reports[4].original_sha256, obstracts_post_id=uuid4(),
    )
    with pytest.raises(CommandError, match="not eligible in Core"):
        invoke("preview", topic, reports[4])
    host.assert_not_called()


@pytest.mark.django_db
def test_apply_rechecks_hosted_denial_and_post_lock_age(member_case, monkeypatch):
    topic, _, _, reports, host = member_case
    original = topic_catalogue_snapshot()
    checkpoint = invoke("preview", topic, reports[4])["review_checkpoint"]
    host.side_effect = ValueError("Hosted public report visibility could not be verified.")
    with pytest.raises(CommandError, match="Hosted public report visibility"):
        invoke("apply", topic, reports[4], checkpoint)

    host.side_effect = None
    clock = {"value": 0}
    real_lock = reviewed_membership.lock_topic_publication

    def lock_after_deadline():
        real_lock()
        clock["value"] = reviewed_membership.MAX_HOSTED_EVIDENCE_AGE_SECONDS + 1

    monkeypatch.setattr(reviewed_membership, "monotonic", lambda: clock["value"])
    monkeypatch.setattr(reviewed_membership, "lock_topic_publication", lock_after_deadline)
    with pytest.raises(CommandError, match="evidence expired"):
        invoke("apply", topic, reports[4], checkpoint)
    assert topic_catalogue_snapshot() == original
    assert ReviewedTopicMemberChange.objects.count() == 0


@pytest.mark.django_db
def test_revert_refuses_catalogue_or_visibility_drift(member_case):
    topic, _, _, reports, _ = member_case
    checkpoint = invoke("preview", topic, reports[4])["review_checkpoint"]
    invoke("apply", topic, reports[4], checkpoint)
    File.objects.filter(pk=reports[1].pk).update(tlp_level=TLP_Levels.RED)
    with pytest.raises(CommandError, match="not all eligible in Core"):
        invoke("revert", topic, reports[4], checkpoint)
    File.objects.filter(pk=reports[1].pk).update(tlp_level=TLP_Levels.CLEAR)

    topic.members.add(reports[5].embedding_id)
    Cluster.objects.filter(pk=topic.pk).update(public_member_count=4)
    after = topic_catalogue_snapshot()
    with pytest.raises(CommandError, match="differs from the recorded post-apply state"):
        invoke("revert", topic, reports[4], checkpoint)
    assert topic_catalogue_snapshot() == after
    assert ReviewedTopicMemberChange.objects.get(pk=checkpoint).reverted_at is None


@pytest.mark.django_db
@pytest.mark.parametrize("changed", ("source", "vector"))
def test_revert_refuses_retained_source_revision_drift(member_case, changed):
    topic, _, _, reports, host = member_case
    checkpoint = invoke("preview", topic, reports[4])["review_checkpoint"]
    invoke("apply", topic, reports[4], checkpoint)
    after = topic_catalogue_snapshot()
    host.reset_mock()
    if changed == "source":
        File.objects.filter(pk=reports[0].pk).update(sources=["https://example.com/updated"])
    else:
        DocumentEmbedding.objects.filter(pk=reports[0].embedding_id).update(embedding=[2] * 512)
    with pytest.raises(CommandError, match="Retained report evidence changed"):
        invoke("revert", topic, reports[4], checkpoint)
    host.assert_not_called()
    assert topic_catalogue_snapshot() == after
    assert ReviewedTopicMemberChange.objects.get(pk=checkpoint).reverted_at is None


@pytest.mark.django_db
def test_audit_write_error_rolls_back_member_add(member_case, monkeypatch):
    topic, _, _, reports, _ = member_case
    checkpoint = invoke("preview", topic, reports[4])["review_checkpoint"]
    original = topic_catalogue_snapshot()
    monkeypatch.setattr(ReviewedTopicMemberChange.objects, "create", Mock(side_effect=RuntimeError("Audit error")))
    with pytest.raises(RuntimeError, match="Audit error"):
        invoke("apply", topic, reports[4], checkpoint)
    assert topic_catalogue_snapshot() == original


@pytest.mark.django_db
def test_inverse_audit_error_rolls_back_member_removal(member_case, monkeypatch):
    topic, _, _, reports, _ = member_case
    checkpoint = invoke("preview", topic, reports[4])["review_checkpoint"]
    invoke("apply", topic, reports[4], checkpoint)
    after = topic_catalogue_snapshot()
    monkeypatch.setattr(reviewed_membership.timezone, "now", Mock(side_effect=RuntimeError("Audit error")))
    with pytest.raises(RuntimeError, match="Audit error"):
        invoke("revert", topic, reports[4], checkpoint)
    assert topic_catalogue_snapshot() == after
    assert ReviewedTopicMemberChange.objects.get(pk=checkpoint).reverted_at is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("same_member", (True, False))
def test_concurrent_member_changes_commit_only_one_approved_delta(member_case, same_member):
    topic, _, _, reports, host = member_case
    incoming = (reports[4], reports[4] if same_member else reports[5])
    checkpoints = [invoke("preview", topic, report)["review_checkpoint"] for report in incoming]
    rendezvous = Barrier(2, timeout=10)
    host.side_effect = lambda _: rendezvous.wait()

    def publish(i):
        try:
            return invoke("apply", topic, incoming[i], checkpoints[i])["status"]
        except CommandError as error:
            assert "changed during hosted verification" in str(error)
            return "stale"
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        statuses = set(executor.map(publish, range(2)))
    assert statuses == {"applied", "already_applied" if same_member else "stale"}
    assert published_topics().get(pk=topic.pk).files_count == 3
    assert ReviewedTopicMemberChange.objects.count() == 1
