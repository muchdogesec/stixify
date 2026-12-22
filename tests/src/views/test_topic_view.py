import uuid
from unittest.mock import patch

import pytest

from stixify.classifier.models import Cluster, DocumentEmbedding, TopicContinuation
from stixify.web.models import File
from stixify.web.topics import TopicDetailSerializer, TopicSerializer, TopicView
from stixify.web import models as ob_models
from dogesec_commons.utils import Pagination

from tests.utils import Transport

# ── fixtures ──────────────────────────────────────────────────────────────────

CLUSTER_1_ID = uuid.UUID("a1111111-1111-1111-1111-111111111111")
CLUSTER_2_ID = uuid.UUID("a2222222-2222-2222-2222-222222222222")
HIDDEN_CLUSTER_ID = uuid.UUID("a3333333-3333-3333-3333-333333333333")

# 512-dimensional unit vectors
VEC1 = [1.0] + [0.0] * 511
VEC2 = [0.0, 1.0] + [0.0] * 510


@pytest.fixture
def posts_with_clusters(more_files):
    """Attach DocumentEmbeddings and two Clusters to the first two files."""
    file1 = more_files[0]
    file2 = more_files[1]

    emb1 = DocumentEmbedding.objects.create(
        id=file1.id, text="Iran cyber ops text", embedding=VEC1
    )
    emb2 = DocumentEmbedding.objects.create(
        id=file2.id, text="Ransomware overview text", embedding=VEC2
    )

    file1.embedding = emb1
    file1.tlp_level = ob_models.TLP_Levels.CLEAR
    file1.save(update_fields=["embedding", "tlp_level"])
    file2.embedding = emb2
    file2.tlp_level = ob_models.TLP_Levels.GREEN
    file2.save(update_fields=["embedding", "tlp_level"])

    ob_models.Job.objects.create(file=file1, state=ob_models.JobState.COMPLETED)
    ob_models.Job.objects.create(file=file2, state=ob_models.JobState.COMPLETED)

    # cluster1 contains both files; cluster2 contains only file2
    cluster1 = Cluster.objects.create(
        id=CLUSTER_1_ID, public_member_count=2,
        label="Iran Cyber Threats",
        description="Iran-aligned cyber operations",
    )
    cluster1.members.set([emb1, emb2])

    cluster2 = Cluster.objects.create(
        id=CLUSTER_2_ID, public_member_count=1,
        label="Ransomware Campaigns",
        description="Ransomware activity overview",
    )
    cluster2.members.set([emb2])
    cluster3 = Cluster.objects.create(
        id=HIDDEN_CLUSTER_ID,
        label="",
        description="This cluster should be hidden because it has no label",
    )
    cluster3.members.set([emb1, emb2])

    return [
        file1,
        file2,
        dict(
            emb1=emb1,
            emb2=emb2,
            cluster1=cluster1,
            cluster2=cluster2,
            hidden_cluster=cluster3,
        )
    ]


# ── class-level checks ────────────────────────────────────────────────────────


def test_class_variables():
    assert TopicView.openapi_tags == ["Topics"]
    assert TopicView.lookup_url_kwarg == "topic_id"
    assert isinstance(TopicView.pagination_class, Pagination)
    assert TopicView.pagination_class.results_key == "topics"


# ── list ──────────────────────────────────────────────────────────────────────


@pytest.mark.django_db
def test_list_topics_empty(client, api_schema):
    resp = client.get("/api/v1/topics/")
    assert resp.status_code == 200
    assert resp.data["total_results_count"] == 0
    assert resp.data["topics"] == []
    api_schema["/api/v1/topics/"]["GET"].validate_response(
        Transport.get_st_response(resp)
    )


@pytest.mark.django_db
def test_list_topics(client, posts_with_clusters, api_schema):
    resp = client.get("/api/v1/topics/")
    assert resp.status_code == 200
    assert resp.data["total_results_count"] == 2
    ids = {t["id"] for t in resp.data["topics"]}
    assert ids == {str(CLUSTER_1_ID), str(CLUSTER_2_ID)}
    api_schema["/api/v1/topics/"]["GET"].validate_response(
        Transport.get_st_response(resp)
    )


@pytest.mark.django_db
def test_list_topics_posts_count(client, posts_with_clusters, api_schema):
    resp = client.get("/api/v1/topics/")
    assert resp.status_code == 200
    by_id = {t["id"]: t for t in resp.data["topics"]}
    # cluster1 has both files; cluster2 has only file2
    assert by_id[str(CLUSTER_1_ID)]["files_count"] == 2
    assert by_id[str(CLUSTER_2_ID)]["files_count"] == 1
    api_schema["/api/v1/topics/"]["GET"].validate_response(
        Transport.get_st_response(resp)
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    ["label_query", "expected_ids"],
    [
        ("Iran", [CLUSTER_1_ID]),
        ("ransomware", [CLUSTER_2_ID]),
        ("Cyber", [CLUSTER_1_ID]),  # case-insensitive
        ("campaign", [CLUSTER_2_ID]),  # substring
        ("Threats Campaigns", []),  # no partial-match across words like this
    ],
)
def test_list_topics_label_filter(
    client, posts_with_clusters, api_schema, label_query, expected_ids
):
    resp = client.get("/api/v1/topics/", query_params={"label": label_query})
    assert resp.status_code == 200
    ids = {uuid.UUID(t["id"]) for t in resp.data["topics"]}
    assert ids == set(expected_ids)
    api_schema["/api/v1/topics/"]["GET"].validate_response(
        Transport.get_st_response(resp)
    )


@pytest.mark.django_db
def test_topic_membership_index_uses_current_public_topics(client, posts_with_clusters, api_schema):
    file1, file2, _ = posts_with_clusters
    previous_topic_id = uuid.uuid4()
    TopicContinuation.objects.create(previous_topic_id=previous_topic_id, next_topic_id=CLUSTER_1_ID)
    route = "/api/v1/topics/memberships/"
    first_page = client.get(route, query_params={"page_size": 1})
    assert first_page.status_code == 200
    assert first_page.data["total_results_count"] == 2
    assert first_page["Cache-Control"] == "private, no-store"
    topic = first_page.data["topics"][0]
    assert topic["id"] == str(CLUSTER_1_ID)
    assert set(topic["member_ids"]) == {str(file1.pk), str(file2.pk)}
    assert topic["previous_topic_id"] == str(previous_topic_id)
    api_schema[route]["GET"].validate_response(Transport.get_st_response(first_page))

    file1.tlp_level = ob_models.TLP_Levels.RED
    file1.save(update_fields=["tlp_level"])

    after_withdrawal = client.get(route)
    assert after_withdrawal.status_code == 200
    assert after_withdrawal.data["total_results_count"] == 1
    topic = after_withdrawal.data["topics"][0]
    assert topic["id"] == str(CLUSTER_2_ID)
    assert topic["member_ids"] == [str(file2.pk)]
    assert topic["previous_topic_id"] is None
    assert str(previous_topic_id) not in str(after_withdrawal.data)


@pytest.mark.django_db
def test_internal_topic_evidence_only_returns_current_public_originals(settings, posts_with_clusters):
    from django.test import Client

    first, second, _ = posts_with_clusters
    fingerprint = "a" * 64
    File.objects.filter(pk__in=(first.pk, second.pk)).update(original_sha256=fingerprint)
    settings.TOPIC_EVIDENCE_CORE_SECRET = "synthetic-test-credential"
    ids = [str(first.pk), str(second.pk), str(uuid.uuid4())]
    client = Client()
    path = "/internal/topics/evidence/"

    def request(data=ids, credential=settings.TOPIC_EVIDENCE_CORE_SECRET, topic_id=CLUSTER_1_ID):
        return client.post(path, {"report_ids": data, "topic_id": str(topic_id)}, content_type="application/json",
                           HTTP_AUTHORIZATION=f"Bearer {credential}")

    assert request(credential="incorrect").status_code == 403
    assert request([str(first.pk)] * 101).status_code == 400
    assert request([{"id": str(first.pk)}]).status_code == 400
    result = request()
    assert result.json() == {"evidence": {str(first.pk): fingerprint, str(second.pk): fingerprint}}
    assert "no-store" in result["Cache-Control"]
    assert request(topic_id=CLUSTER_2_ID).json() == {"evidence": {str(second.pk): fingerprint}}
    assert request(topic_id=HIDDEN_CLUSTER_ID).json() == {"evidence": {}}
    File.objects.filter(pk=first.pk).update(tlp_level=ob_models.TLP_Levels.RED)
    assert request(topic_id=CLUSTER_2_ID).json() == {"evidence": {str(second.pk): fingerprint}}
    ob_models.Job.objects.filter(file=second).update(state=ob_models.JobState.PENDING)
    assert request(topic_id=CLUSTER_2_ID).json() == {"evidence": {}}
    settings.TOPIC_EVIDENCE_CORE_SECRET = ""
    assert request().status_code == 404


@pytest.mark.django_db
def test_list_topics_uses_topic_serializer(client, posts_with_clusters, api_schema):
    resp = client.get("/api/v1/topics/")
    assert resp.status_code == 200
    topic = resp.data["topics"][0]
    # TopicSerializer: id, label, description, files_count
    assert set(topic.keys()) >= {"id", "label", "description", "files_count"}
    # files should NOT be present on the list response
    assert "files" not in topic
    api_schema["/api/v1/topics/"]["GET"].validate_response(
        Transport.get_st_response(resp)
    )


# ── file_id filter ────────────────────────────────────────────────────────────


@pytest.mark.django_db
def test_list_topics_file_id_filter_multiple_clusters(client, posts_with_clusters, api_schema):
    """Test filtering by file_id when the file exists in multiple clusters."""
    file2 = posts_with_clusters[1]
    resp = client.get("/api/v1/topics/", query_params={"file_id": str(file2.id)})
    assert resp.status_code == 200, resp.content
    # file2 is in both cluster1 and cluster2
    ids = {uuid.UUID(t["id"]) for t in resp.data["topics"]}
    assert ids == {CLUSTER_1_ID, CLUSTER_2_ID}
    assert resp.data["total_results_count"] == 2
    api_schema["/api/v1/topics/"]["GET"].validate_response(
        Transport.get_st_response(resp)
    )


@pytest.mark.django_db
def test_list_topics_file_id_filter_single_cluster(client, posts_with_clusters, api_schema):
    """Test filtering by file_id when the file exists in only one cluster."""
    file1 = posts_with_clusters[0]
    resp = client.get("/api/v1/topics/", query_params={"file_id": str(file1.id)})
    assert resp.status_code == 200, resp.content
    # file1 is only in cluster1 (hidden_cluster is excluded due to empty label)
    ids = {uuid.UUID(t["id"]) for t in resp.data["topics"]}
    assert ids == {CLUSTER_1_ID}
    assert resp.data["total_results_count"] == 1
    api_schema["/api/v1/topics/"]["GET"].validate_response(
        Transport.get_st_response(resp)
    )


@pytest.mark.django_db
def test_list_topics_file_id_filter_not_found(client, posts_with_clusters, api_schema):
    """Test filtering by file_id that doesn't exist in any cluster."""
    non_existent_id = uuid.UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    resp = client.get("/api/v1/topics/", query_params={"file_id": str(non_existent_id)})
    assert resp.status_code == 200, resp.content
    assert resp.data["total_results_count"] == 0
    assert resp.data["topics"] == []
    api_schema["/api/v1/topics/"]["GET"].validate_response(
        Transport.get_st_response(resp)
    )


@pytest.mark.django_db
def test_list_topics_file_id_filter_invalid_uuid(client, posts_with_clusters, api_schema):
    """Test filtering by file_id with an invalid UUID format."""
    resp = client.get("/api/v1/topics/", query_params={"file_id": "invalid-uuid"})
    assert resp.status_code == 400
    api_schema["/api/v1/topics/"]["GET"].validate_response(
        Transport.get_st_response(resp)
    )


# ── retrieve ──────────────────────────────────────────────────────────────────


@pytest.mark.django_db
def test_retrieve_topic(client, posts_with_clusters, api_schema):
    resp = client.get(f"/api/v1/topics/{CLUSTER_1_ID}/")
    assert resp.status_code == 200
    assert resp.data["id"] == str(CLUSTER_1_ID)
    assert resp.data["label"] == "Iran Cyber Threats"
    assert resp.data["description"] == "Iran-aligned cyber operations"
    api_schema[f"/api/v1/topics/{{topic_id}}/"]["GET"].validate_response(
        Transport.get_st_response(resp)
    )


@pytest.mark.django_db
def test_retrieve_topic_file_ids(client, posts_with_clusters, api_schema):
    resp = client.get(f"/api/v1/topics/{CLUSTER_1_ID}/")
    assert resp.status_code == 200
    assert "files" in resp.data
    assert {p["id"] for p in resp.data["files"]} == {str(posts_with_clusters[0].id), str(posts_with_clusters[1].id)}
    assert set(resp.data["files"][0].keys()) == {"id", "title", "identity_id"}
    api_schema["/api/v1/topics/{topic_id}/"]["GET"].validate_response(
        Transport.get_st_response(resp)
    )

    # cluster2 only has file2
    resp2 = client.get(f"/api/v1/topics/{CLUSTER_2_ID}/")
    assert resp2.status_code == 200
    assert [p["id"] for p in resp2.data["files"]] == [str(posts_with_clusters[1].id)]
    api_schema["/api/v1/topics/{topic_id}/"]["GET"].validate_response(
        Transport.get_st_response(resp2)
    )


@pytest.mark.django_db
def test_retrieve_topic_uses_detail_serializer(client, posts_with_clusters, api_schema):
    resp = client.get(f"/api/v1/topics/{CLUSTER_1_ID}/")
    assert resp.status_code == 200
    # TopicDetailSerializer adds files with file metadata.
    assert "files" in resp.data
    assert resp.data['files_count'] == 2
    api_schema["/api/v1/topics/{topic_id}/"]["GET"].validate_response(
        Transport.get_st_response(resp)
    )


@pytest.mark.django_db
def test_retrieve_topic_not_found(client, api_schema):
    missing_id = uuid.UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
    resp = client.get(f"/api/v1/topics/{missing_id}/")
    assert resp.status_code == 404
    api_schema["/api/v1/topics/{topic_id}/"]["GET"].validate_response(
        Transport.get_st_response(resp)
    )


@pytest.mark.django_db
def test_build_clusters_action(client, celery_eager):
    with patch("stixify.worker.topics.build_topic_clusters.run") as mock_task:
        resp = client.patch("/api/v1/topics/build_clusters/")
        assert resp.status_code == 201
        data = resp.json()
        job_id = data.get("id")
        assert job_id

        job = ob_models.Job.objects.get(pk=job_id)
        assert job.type == ob_models.JobType.BUILD_CLUSTERS
        assert job.state == ob_models.JobState.PROCESSING
        mock_task.assert_called_once_with(uuid.UUID(job_id), force=False)


@pytest.mark.django_db
@pytest.mark.parametrize("force", [False, True])
def test_hosted_build_route_requires_the_reviewed_workflow(client, settings, force):
    settings.REQUIRE_TOPIC_REVIEW_CHECKPOINT = True
    with patch("stixify.web.topics.build_topic_clusters.si") as enqueue:
        response = client.patch("/api/v1/topics/build_clusters/", {"force": force}, content_type="application/json")
    assert response.status_code == 409
    assert not ob_models.Job.objects.filter(type=ob_models.JobType.BUILD_CLUSTERS).exists()
    enqueue.assert_not_called()


@pytest.mark.parametrize("force", [False, True])
def test_hosted_worker_requires_a_reviewed_checkpoint(settings, force):
    from stixify.classifier.tasks import run_clustering

    settings.REQUIRE_TOPIC_REVIEW_CHECKPOINT = True
    with patch("stixify.classifier.tasks._run_full_clustering") as rebuild:
        with pytest.raises(ValueError, match="requires a reviewed checkpoint"):
            run_clustering(force=force)
        rebuild.assert_not_called()
        run_clustering(force=True, review_checkpoint="a" * 64)
        rebuild.assert_called_once()


@pytest.mark.django_db
def test_topic_file_filter_cannot_match_a_private_member(client, posts_with_clusters):
    first, second, data = posts_with_clusters
    File.objects.filter(pk=first.pk).update(tlp_level=ob_models.TLP_Levels.AMBER)
    cluster = data["cluster2"]
    # The published count still matches, even if a restricted member is
    # attached to a cluster that already has one valid public member.
    cluster.members.add(data["emb1"])

    public_response = client.get("/api/v1/topics/", {"file_id": second.pk})
    assert public_response.status_code == 200
    assert public_response.data["total_results_count"] == 1

    private_response = client.get("/api/v1/topics/", {"file_id": first.pk})
    assert private_response.status_code == 200
    assert private_response.data["total_results_count"] == 0


@pytest.mark.django_db
def test_topics_revoke_when_an_input_loses_public_visibility(client, posts_with_clusters):
    first, second, data = posts_with_clusters
    url = f"/api/v1/topics/{data['cluster1'].pk}/"
    assert client.get(url).status_code == 200

    File.objects.filter(pk=first.pk).update(tlp_level=ob_models.TLP_Levels.AMBER)
    assert client.get(url).status_code == 404
    assert client.get(f"/api/v1/topics/{data['cluster2'].pk}/").status_code == 200
    assert client.get("/api/v1/topics/").data["total_results_count"] == 1


@pytest.mark.django_db
def test_legacy_topics_stay_hidden_even_if_their_current_members_are_public(client, posts_with_clusters):
    _, _, data = posts_with_clusters
    cluster = data["cluster1"]
    cluster.public_member_count = None
    cluster.save(update_fields=["public_member_count"])

    assert client.get(f"/api/v1/topics/{cluster.pk}/").status_code == 404
    assert client.get("/api/v1/topics/").data["total_results_count"] == 1


@pytest.mark.django_db
def test_public_clustering_input_excludes_private_and_detached_embeddings(posts_with_clusters):
    from stixify.classifier.tasks import public_embeddings

    first, second, data = posts_with_clusters
    File.objects.filter(pk=first.pk).update(tlp_level=ob_models.TLP_Levels.RED)
    DocumentEmbedding.objects.create(text="Detached embedding", embedding=VEC1)
    assert list(public_embeddings().values_list("pk", flat=True)) == [uuid.UUID(data["emb2"].pk)]


@pytest.mark.django_db
def test_topic_model_refits_after_public_training_input_is_revoked(tmp_path, posts_with_clusters):
    import joblib

    from stixify.classifier.tasks import _load_reusable_model

    first, _, data = posts_with_clusters
    path = tmp_path / "model"
    joblib.dump({
        "label_to_cluster_id": {0: str(data["cluster1"].pk)},
        "training_document_ids": [uuid.UUID(data["emb1"].pk)],
    }, path)
    assert _load_reusable_model(path) is not None

    File.objects.filter(pk=first.pk).update(tlp_level=ob_models.TLP_Levels.AMBER)
    assert _load_reusable_model(path) is None


@pytest.mark.django_db
def test_topic_preview_counts_candidates_without_publishing_or_labelling(settings, posts_with_clusters):
    from stixify.classifier.tasks import preview_topic_clusters

    settings.CLASSIFIER_MAX_LABEL_CALLS = 1
    before = Cluster.objects.count()
    with (
        patch("stixify.classifier.tasks.hdbscan.HDBSCAN") as hdbscan,
        patch("stixify.classifier.tasks._label_cluster") as provider,
    ):
        hdbscan.return_value.fit_predict.return_value = [0, -1]
        result = preview_topic_clusters(min_cluster_size=2)
        assert len(result.pop("review_checkpoint")) == 64
        assert result == {
            "public_embeddings": 2, "proposed_topics": 1, "unassigned_reports": 1,
            "provider_calls_required": 1, "provider_call_limit": 1,
        }
        provider.assert_not_called()
    assert Cluster.objects.count() == before


@pytest.mark.django_db
def test_review_checkpoint_rejects_changed_samples_before_provider(settings, tmp_path, posts_with_clusters):
    from stixify.classifier.tasks import _run_full_clustering, preview_topic_clusters

    settings.CLASSIFIER_MAX_LABEL_CALLS = 1
    _, _, data = posts_with_clusters
    before = set(Cluster.objects.values_list("pk", flat=True))
    with (
        patch("stixify.classifier.tasks.hdbscan.HDBSCAN") as hdbscan,
        patch("stixify.classifier.tasks._label_samples") as labels,
    ):
        hdbscan.return_value.fit_predict.return_value = [0, 0]
        checkpoint = preview_topic_clusters(min_cluster_size=2)["review_checkpoint"]
        assert preview_topic_clusters(min_cluster_size=2)["review_checkpoint"] == checkpoint
        DocumentEmbedding.objects.filter(pk=data["emb1"].pk).update(text="Changed evidence")
        with pytest.raises(RuntimeError, match="candidates changed after review"):
            _run_full_clustering(tmp_path / "model", 2, 1, review_checkpoint=checkpoint)
        labels.assert_not_called()

    assert set(Cluster.objects.values_list("pk", flat=True)) == before


@pytest.mark.django_db
def test_topic_build_keeps_previous_topics_when_label_budget_is_exceeded(settings, tmp_path, posts_with_clusters):
    from stixify.classifier.tasks import _run_full_clustering

    settings.CLASSIFIER_MAX_LABEL_CALLS = 0
    before = Cluster.objects.count()
    with (
        patch("stixify.classifier.tasks.hdbscan.HDBSCAN") as hdbscan,
        patch("stixify.classifier.tasks._label_cluster") as provider,
    ):
        hdbscan.return_value.fit_predict.return_value = [0, 0]
        with pytest.raises(RuntimeError, match="configured limit is 0"):
            _run_full_clustering(tmp_path / "model", min_cluster_size=2, workers=1)
        provider.assert_not_called()
    assert Cluster.objects.count() == before


@pytest.mark.django_db
def test_full_topic_rebuild_leaves_no_candidates_after_label_failure(tmp_path, posts_with_clusters):
    from stixify.classifier.tasks import _run_full_clustering

    _, _, data = posts_with_clusters
    ids = [uuid.UUID(data[key].pk) for key in ("emb1", "emb2")]
    previous = set(Cluster.objects.values_list("pk", flat=True))
    model_path = tmp_path / "model"
    with (
        patch("stixify.classifier.tasks._fit_public_topics", return_value=(object(), ids, {0: ids})),
        patch("stixify.classifier.tasks._label_cluster", side_effect=ValueError("provider failure")),
        pytest.raises(RuntimeError, match="Labelling failed"),
    ):
        _run_full_clustering(model_path, min_cluster_size=2, workers=1)

    assert set(Cluster.objects.values_list("pk", flat=True)) == previous
    assert not model_path.exists()


@pytest.mark.django_db
def test_full_topic_rebuild_checks_visibility_again_after_labeling(tmp_path, posts_with_clusters):
    from stixify.classifier.tasks import _run_full_clustering

    first, _, data = posts_with_clusters
    ids = [uuid.UUID(data[key].pk) for key in ("emb1", "emb2")]
    previous = set(Cluster.objects.values_list("pk", flat=True))
    model_path = tmp_path / "model"

    def label_then_withdraw(*args):
        File.objects.filter(pk=first.pk).update(tlp_level=ob_models.TLP_Levels.AMBER)
        return {0: ("Pending label", "Synthetic incident")}

    with (
        patch("stixify.classifier.tasks._fit_public_topics", return_value=(object(), ids, {0: ids})),
        patch("stixify.classifier.tasks._label_samples", side_effect=label_then_withdraw),
        pytest.raises(RuntimeError, match="Public topic inputs changed"),
    ):
        _run_full_clustering(model_path, min_cluster_size=2, workers=1)

    assert set(Cluster.objects.values_list("pk", flat=True)) == previous
    assert not model_path.exists()


@pytest.mark.parametrize(
    ("previous", "candidates", "expected"),
    [
        ({"old": {1, 2}}, {0: [1, 2]}, {"old": 0}),
        ({"old": {1, 2}}, {0: [1, 2, 3]}, {"old": 0}),
        ({"old": {1, 2}}, {0: [1, 2, 3, 4]}, {}),
        ({"old": {1, 2}}, {0: [1, 2], 1: [2, 3]}, {}),
        ({"old": {1, 2}}, {0: [1, 3], 1: [2, 4]}, {}),
        ({"old": {1, 2}, "other": {3, 4}}, {0: [1, 2, 3, 4]}, {}),
        ({"old": {1, 2, 3}}, {0: [1, 2]}, {}),
        ({"old": {1, 2}}, {0: [3, 4]}, {}),
    ],
)
def test_topic_continuation_requires_unambiguous_retained_members(previous, candidates, expected):
    from stixify.classifier.tasks import _public_topic_continuations

    assert _public_topic_continuations(previous, candidates) == expected


@pytest.mark.django_db
def test_full_topic_rebuild_rolls_back_if_replacing_the_model_fails(tmp_path, posts_with_clusters):
    from stixify.classifier.tasks import _run_full_clustering

    Cluster.objects.filter(pk=CLUSTER_2_ID).update(public_member_count=None)
    _, _, data = posts_with_clusters
    ids = [uuid.UUID(data[key].pk) for key in ("emb1", "emb2")]
    previous = set(Cluster.objects.values_list("pk", flat=True))
    model_path = tmp_path / "model"
    model_path.write_bytes(b"previous model")

    with (
        patch("stixify.classifier.tasks._fit_public_topics", return_value=(object(), ids, {0: ids})),
        patch("stixify.classifier.tasks._label_cluster", return_value={"label": "Replacement"}),
        patch("stixify.classifier.tasks._save_topic_model", side_effect=OSError("model storage failed")),
        pytest.raises(OSError, match="model storage failed"),
    ):
        _run_full_clustering(model_path, min_cluster_size=2, workers=1)

    assert set(Cluster.objects.values_list("pk", flat=True)) == previous
    assert model_path.read_bytes() == b"previous model"
    assert not TopicContinuation.objects.exists()


@pytest.mark.django_db
def test_full_topic_rebuild_replaces_topics_with_labelled_members(tmp_path, posts_with_clusters):
    import joblib

    from stixify.classifier.tasks import _run_full_clustering, preview_topic_clusters

    Cluster.objects.filter(pk=CLUSTER_2_ID).update(public_member_count=None)
    _, _, data = posts_with_clusters
    ids = [uuid.UUID(data[key].pk) for key in ("emb1", "emb2")]
    model_path = tmp_path / "model"

    with (
        patch("stixify.classifier.tasks._fit_topic_groups", return_value=(object(), {0: ids})),
        patch("stixify.classifier.tasks._label_cluster", return_value={"label": "Verified incident"}),
    ):
        checkpoint = preview_topic_clusters(min_cluster_size=2)["review_checkpoint"]
        _run_full_clustering(model_path, min_cluster_size=2, workers=1, review_checkpoint=checkpoint)

    published = Cluster.objects.get()
    assert (published.label, published.public_member_count) == ("Verified incident", 2)
    assert set(published.members.values_list("pk", flat=True)) == set(ids)
    assert joblib.load(model_path)["label_to_cluster_id"] == {0: str(published.pk)}
    assert list(TopicContinuation.objects.values_list("previous_topic_id", "next_topic_id")) == [
        (CLUSTER_1_ID, published.pk),
    ]


@pytest.mark.django_db
def test_ranked_publication_and_withdrawal(client, settings, tmp_path, posts_with_clusters, more_files):
    from stixify.classifier.tasks import preview_topic_clusters, run_clustering

    settings.CLASSIFIER_MODEL_PATH = str(tmp_path / "model")
    settings.CLASSIFIER_MAX_LABEL_CALLS = 1
    first, second, data = posts_with_clusters
    ids = [uuid.UUID(data[key].pk) for key in ("emb1", "emb2")]
    DocumentEmbedding.objects.filter(pk=ids[0]).update(text="APT41 report | First public subject")
    DocumentEmbedding.objects.filter(pk=ids[1]).update(text="APT43 report | Second public subject")
    File.objects.filter(pk=first.pk).update(
        original_sha256="a" * 64, sources=["https://source-one.example/report"],
    )
    File.objects.filter(pk=second.pk).update(
        original_sha256="b" * 64, sources=["https://source-two.example/report"],
    )
    private = more_files[2]
    foreign_identity = type(first.identity).objects.create(
        id=f"identity--{uuid.uuid4()}", created=first.identity.created,
        modified=first.identity.modified, stix={**first.identity.stix, "name": "Other team"},
    )
    embedding = DocumentEmbedding.objects.create(id=private.pk, text="Private evidence", embedding=VEC1)
    File.objects.filter(pk=private.pk).update(
        identity=foreign_identity, embedding=embedding, tlp_level=ob_models.TLP_Levels.AMBER,
        original_sha256="c" * 64, sources=["https://source-three.example/report"],
    )
    ob_models.Job.objects.create(file=private, state=ob_models.JobState.COMPLETED)

    def fit_public_only(eligible_ids, vectors, *args, **kwargs):
        assert set(eligible_ids) == set(ids)
        return object(), {0: ids}

    with (
        patch("stixify.classifier.tasks._fit_topic_groups", side_effect=fit_public_only) as fit,
        patch("stixify.classifier.tasks._label_cluster", return_value={"label": "Reviewed incident"}) as label,
    ):
        preview = preview_topic_clusters(reviewed_selection="eom")
        assert preview["candidate_report_ids"] == [sorted(map(str, ids))]
        assert preview["provider_calls_required"] == 1
        assert preview["mixed_actor_candidates"] == [
            {"candidate_number": 1, "actor_names": ["APT41", "APT43"]},
        ]
        label.assert_not_called()
        with pytest.raises(RuntimeError, match="candidates changed after review"):
            run_clustering(force=True, workers=1, reviewed_selection="leaf",
                           review_checkpoint=preview["review_checkpoint"])
        label.assert_not_called()

        run_clustering(force=True, workers=1, reviewed_selection="eom",
                       review_checkpoint=preview["review_checkpoint"])
        published = Cluster.objects.get()
        assert set(published.members.values_list("pk", flat=True)) == set(ids)
        assert label.call_count == 1
        assert "Private evidence" not in label.call_args.args[0]
        topic_url = f"/api/v1/topics/{published.pk}/"
        visible = client.get(topic_url)
        assert visible.status_code == 200
        assert {row["id"] for row in visible.json()["files"]} == set(map(str, ids))
        assert client.get("/api/v1/topics/", {"file_id": private.pk}).data["total_results_count"] == 0

        File.objects.filter(pk=first.pk).update(tlp_level=ob_models.TLP_Levels.AMBER)
        fit.reset_mock()
        run_clustering()
        fit.assert_not_called()
        assert label.call_count == 1
        assert Cluster.objects.get().pk == published.pk
        assert client.get(topic_url).status_code == 404
        assert client.get("/api/v1/topics/", {"file_id": second.pk}).data["total_results_count"] == 0


@pytest.mark.django_db
def test_public_input_audit_counts_restricted_and_incomplete_embeddings(posts_with_clusters):
    from stixify.classifier.evaluation import public_input_eligibility

    first, second, _ = posts_with_clusters
    ob_models.Job.objects.filter(file=first).delete()
    ob_models.Job.objects.create(file=first, state=ob_models.JobState.PENDING)
    ob_models.Job.objects.filter(file=second).delete()
    ob_models.Job.objects.create(file=second, state=ob_models.JobState.COMPLETED)
    File.objects.filter(pk=second.pk).update(tlp_level=ob_models.TLP_Levels.AMBER)

    assert public_input_eligibility([first.embedding_id]) == {
        "nonpublic_embeddings": 1,
        "nonpublic_in_snapshot": 0,
        "snapshot_without_completed_import": 1,
    }
    assert public_input_eligibility([second.embedding_id])["nonpublic_in_snapshot"] == 1



@pytest.mark.django_db
def test_incremental_topics_admit_imports_completed_after_the_last_fit(posts_with_clusters):
    from django.utils import timezone

    from stixify.classifier.tasks import _new_public_embeddings, public_embeddings

    first, second, data = posts_with_clusters
    since = data["cluster1"].created_at
    original = ob_models.Job.objects.get(file=first)
    original.state = ob_models.JobState.PENDING
    original.save(update_fields=["state"])
    ob_models.Job.objects.create(
        file=first, type=ob_models.JobType.REPROCESS_FILES,
        state=ob_models.JobState.COMPLETED, completion_time=timezone.now(),
    )
    assert list(public_embeddings().values_list("pk", flat=True)) == [uuid.UUID(str(second.embedding_id))]
    assert not _new_public_embeddings(since).exists()

    original.state = ob_models.JobState.COMPLETED
    original.completion_time = timezone.now()
    original.save(update_fields=["state", "completion_time"])
    assert list(_new_public_embeddings(since).values_list("pk", flat=True)) == [uuid.UUID(str(first.embedding_id))]


@pytest.mark.django_db
def test_preview_membership_changes_show_public_merges_splits_and_omissions(posts_with_clusters):
    from stixify.classifier.tasks import _public_membership_changes

    _, _, data = posts_with_clusters
    first, second = (uuid.UUID(data[key].pk) for key in ("emb1", "emb2"))
    result = _public_membership_changes({8: {first}, 3: {second}})
    assert result == {
        "published_topics": [
            {
                "topic_id": str(CLUSTER_1_ID),
                "public_reports": 2,
                "reports_omitted": 0,
                "overlaps": [{"candidate_number": 1, "reports": 1}, {"candidate_number": 2, "reports": 1}],
            },
            {
                "topic_id": str(CLUSTER_2_ID),
                "public_reports": 1,
                "reports_omitted": 0,
                "overlaps": [{"candidate_number": 2, "reports": 1}],
            },
        ],
        "split_topic_count": 1,
        "retired_topic_count": 0,
        "merge_candidate_numbers": [2],
        "new_candidate_numbers": [],
        "reports_new_to_topics": 0,
    }

    result = _public_membership_changes({8: {first}})
    assert result["retired_topic_count"] == 1
    assert [topic["reports_omitted"] for topic in result["published_topics"]] == [1, 1]


@pytest.mark.django_db
def test_membership_changes_omit_a_withdrawn_topic_and_unlabelled_topics(posts_with_clusters):
    from stixify.classifier.tasks import _public_membership_changes

    first, _, data = posts_with_clusters
    File.objects.filter(pk=first.pk).update(tlp_level=ob_models.TLP_Levels.AMBER)

    result = _public_membership_changes({0: {uuid.UUID(data["emb2"].pk)}})
    assert result["published_topics"] == [{
        "topic_id": str(CLUSTER_2_ID),
        "public_reports": 1,
        "reports_omitted": 0,
        "overlaps": [{"candidate_number": 1, "reports": 1}],
    }]
    assert result["merge_candidate_numbers"] == []


@pytest.mark.django_db
def test_reviewed_report_exclusions_match_preview_and_publication(settings, tmp_path, posts_with_clusters, more_files):
    import json
    from io import StringIO
    from django.core.management import call_command
    from stixify.classifier.tasks import preview_topic_clusters, run_clustering

    first, second, _ = posts_with_clusters
    outlier = more_files[2]
    outlier_embedding = DocumentEmbedding.objects.create(
        id=outlier.pk, text="APT43 report | unrelated evidence", embedding=VEC1,
    )
    File.objects.filter(pk=outlier.pk).update(embedding=outlier_embedding, tlp_level=ob_models.TLP_Levels.GREEN)
    ob_models.Job.objects.create(file=outlier, state=ob_models.JobState.COMPLETED)
    included = [uuid.UUID(str(report.pk)) for report in (first, second)]
    excluded = uuid.UUID(str(outlier.pk))
    settings.CLASSIFIER_MODEL_PATH = str(tmp_path / "topic-model")
    settings.CLASSIFIER_MAX_LABEL_CALLS = 1

    with (
        patch("stixify.classifier.tasks._fit_reviewed_shortlist", return_value=(object(), {7: [*included, excluded]})),
        patch("stixify.classifier.tasks._label_cluster", return_value={"label": "Reviewed topic"}) as label,
    ):
        baseline = preview_topic_clusters(reviewed_selection="eom")
        output = StringIO()
        call_command(
            "build_clusters", "--preview", "--reviewed-selection", "eom",
            "--exclude-reviewed-report", str(excluded), stdout=output,
        )
        corrected = json.loads(output.getvalue())
        assert corrected["reviewed_excluded_report_ids"] == [str(excluded)]
        assert corrected["candidate_report_ids"] == [sorted(map(str, included))]
        assert corrected["review_checkpoint"] != baseline["review_checkpoint"]
        with pytest.raises(ValueError, match="current public candidate"):
            preview_topic_clusters(reviewed_selection="eom", reviewed_exclusions=[uuid.uuid4()])
        with pytest.raises(ValueError, match="unique"):
            preview_topic_clusters(reviewed_selection="eom", reviewed_exclusions=[excluded, excluded])
        with pytest.raises(ValueError, match="at least two members"):
            preview_topic_clusters(reviewed_selection="eom", reviewed_exclusions=[included[0], excluded])
        with pytest.raises(RuntimeError, match="candidates changed after review"):
            run_clustering(force=True, workers=1, reviewed_selection="eom", review_checkpoint=corrected["review_checkpoint"])
        label.assert_not_called()

        run_clustering(
            force=True, workers=1, reviewed_selection="eom",
            review_checkpoint=corrected["review_checkpoint"], reviewed_exclusions=[excluded],
        )
        published = Cluster.objects.get()
        assert set(published.members.values_list("pk", flat=True)) == set(included)
        assert "APT43 report | unrelated evidence" not in label.call_args.args[0]
