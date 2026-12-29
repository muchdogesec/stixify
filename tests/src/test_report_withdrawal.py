from uuid import uuid4

import pytest
from django.db import transaction

from stixify.web import models
from stixify.web.withdrawals import (
    WithdrawalConflict,
    begin_report_withdrawal,
    require_current_report_publication,
)


@pytest.fixture
def public_import(stixify_file):
    stixify_file.tlp_level = models.TLP_Levels.GREEN
    stixify_file.original_sha256 = "a" * 64
    stixify_file.save(update_fields=["tlp_level", "original_sha256"])
    import_job = models.Job.objects.create(
        file=stixify_file, type=models.JobType.IMPORT_FILE, state=models.JobState.COMPLETED,
    )
    return stixify_file, import_job


@pytest.mark.django_db
def test_withdrawal_is_scope_bound_one_way_and_idempotent(public_import):
    file, _ = public_import
    scope = {"identity_id": file.identity_id, "original_sha256": file.original_sha256}
    operation_id = uuid4()
    with pytest.raises(WithdrawalConflict):
        begin_report_withdrawal(operation_id, file.pk, **{**scope, "original_sha256": "b" * 64})
    assert models.File.objects.get(pk=file.pk).tlp_level == models.TLP_Levels.GREEN

    operation = begin_report_withdrawal(operation_id, file.pk, **scope)
    assert operation.phase == models.ReportWithdrawal.Phase.QUARANTINED
    assert models.File.objects.get(pk=file.pk).tlp_level == models.TLP_Levels.RED
    assert begin_report_withdrawal(operation_id, file.pk, **scope).pk == operation_id
    with pytest.raises(WithdrawalConflict):
        begin_report_withdrawal(uuid4(), file.pk, **scope)


@pytest.mark.django_db
def test_publication_fence_rejects_old_and_unbound_jobs(public_import):
    stale_file, import_job = public_import
    operation = begin_report_withdrawal(
        uuid4(), stale_file.pk,
        identity_id=stale_file.identity_id, original_sha256=stale_file.original_sha256,
    )
    rebuild_job = models.Job.objects.create(type=models.JobType.REPROCESS_FILES)
    with transaction.atomic():
        locked_file = models.File.objects.select_for_update().get(pk=stale_file.pk)
        with pytest.raises(WithdrawalConflict, match="marking changed"):
            require_current_report_publication(locked_file, stale_file, import_job)
        with pytest.raises(WithdrawalConflict, match="current RED"):
            require_current_report_publication(locked_file, locked_file, rebuild_job)

        operation.phase = models.ReportWithdrawal.Phase.REBUILDING
        operation.rebuild_job = rebuild_job
        operation.save(update_fields=["phase", "rebuild_job"])
        require_current_report_publication(locked_file, locked_file, rebuild_job)
        with pytest.raises(WithdrawalConflict, match="current RED"):
            require_current_report_publication(locked_file, locked_file, import_job)


@pytest.mark.django_db
def test_graph_removal_does_not_advance_until_verified(public_import, monkeypatch):
    from stixify.web.views import ReportView
    from stixify.web.withdrawals import remove_report_withdrawal_graph

    file, _ = public_import
    operation = begin_report_withdrawal(
        uuid4(), file.pk, identity_id=file.identity_id, original_sha256=file.original_sha256,
    )
    attempts = []
    monkeypatch.setattr(ReportView, "remove_report", lambda report_id, **kwargs: attempts.append(report_id))
    monkeypatch.setattr(ReportView, "withdrawal_graph_exists", lambda report_id: True)
    with pytest.raises(WithdrawalConflict, match="still visible"):
        remove_report_withdrawal_graph(operation.pk)
    operation.refresh_from_db()
    assert operation.phase == models.ReportWithdrawal.Phase.QUARANTINED

    monkeypatch.setattr(ReportView, "withdrawal_graph_exists", lambda report_id: False)
    assert remove_report_withdrawal_graph(operation.pk).phase == models.ReportWithdrawal.Phase.GRAPH_REMOVED
    assert remove_report_withdrawal_graph(operation.pk).phase == models.ReportWithdrawal.Phase.GRAPH_REMOVED
    assert attempts == [file.report_id, file.report_id]


@pytest.mark.django_db
def test_dedicated_rebuild_receipt_requires_verified_same_id_graph(public_import, monkeypatch):
    from stixify.web.views import ReportView
    from stixify.web.withdrawals import (
        complete_report_withdrawal, read_report_withdrawal, start_report_withdrawal_rebuild,
    )

    file, _ = public_import
    file.txt2stix_data = {"extractions": []}
    file.save(update_fields=["txt2stix_data"])
    stale_reprocess = models.Job.objects.create(type=models.JobType.REPROCESS_FILES)
    operation = begin_report_withdrawal(
        uuid4(), file.pk, identity_id=file.identity_id, original_sha256=file.original_sha256,
    )
    with pytest.raises(WithdrawalConflict, match="verified graph removal"):
        start_report_withdrawal_rebuild(operation.pk)
    operation.phase = models.ReportWithdrawal.Phase.GRAPH_REMOVED
    operation.save(update_fields=["phase"])
    job = start_report_withdrawal_rebuild(operation.pk)
    assert start_report_withdrawal_rebuild(operation.pk).pk == job.pk
    assert job.extra["file_ids"] == [str(file.pk)]
    assert job.extra["skip_extraction"] is True
    scope = {"identity_id": file.identity_id, "original_sha256": file.original_sha256}
    def read_proof():
        return read_report_withdrawal(operation.pk, file.pk, expected_job_id=job.pk, **scope)

    assert not read_proof()["graph_verified"]
    job.state = models.JobState.COMPLETED
    job.save(update_fields=["state"])
    monkeypatch.setattr(ReportView, "withdrawal_graph_is_red", lambda *_: False)
    assert not read_proof()["graph_verified"]
    monkeypatch.setattr(ReportView, "withdrawal_graph_is_red", lambda *_: True)
    assert read_proof()["graph_verified"]
    for _ in range(2):
        with pytest.raises(WithdrawalConflict, match="verified media retirement receipt"):
            complete_report_withdrawal(operation.pk)
    operation.refresh_from_db()
    assert operation.phase == models.ReportWithdrawal.Phase.REBUILDING
    assert operation.completed_at is None

    # Exercise the separate post-completion worker fence using a fixture
    # representing the eventual terminal state, which cannot be reached here.
    from django.utils import timezone

    operation.phase = models.ReportWithdrawal.Phase.COMPLETED
    operation.completed_at = timezone.now()
    operation.save(update_fields=["phase", "completed_at"])

    new_reprocess = models.Job.objects.create(type=models.JobType.REPROCESS_FILES)
    file.refresh_from_db()
    require_current_report_publication(file, file, new_reprocess)
    for stale in (stale_reprocess, job):
        with pytest.raises(WithdrawalConflict, match="current RED withdrawal rebuild"):
            require_current_report_publication(file, file, stale)


@pytest.mark.django_db
def test_real_graph_readback_fences_quarantine_and_requires_red_marks(
    public_import, cleanup_report_graph, settings, client,
):
    from arango.client import ArangoClient
    from rest_framework.exceptions import NotFound
    from stixify.web.views import ReportView

    file, import_job = public_import
    cleanup_report_graph(file.report_id)
    db = ArangoClient(hosts=settings.ARANGODB_HOST_URL).db(
        settings.ARANGODB_DATABASE + "_database",
        username=settings.ARANGODB_USERNAME, password=settings.ARANGODB_PASSWORD,
    )
    edge_collection = f"{settings.ARANGODB_COLLECTION}_edge_collection"
    if not db.has_collection(edge_collection):
        db.create_collection(edge_collection, edge=True)
    vertices = db.collection(f"{settings.ARANGODB_COLLECTION}_vertex_collection")
    marks = models.TLP_LEVEL_STIX_ID_MAPPING
    vertices.insert({
        "_key": "withdrawal-report-test", "_record_md5_hash": uuid4().hex,
        "_stixify_report_id": file.report_id, "id": file.report_id,
        "type": "report", "created_by_ref": file.identity_id,
        "object_marking_refs": [marks[models.TLP_Levels.RED]],
    })
    operation = begin_report_withdrawal(
        uuid4(), file.pk, identity_id=file.identity_id, original_sha256=file.original_sha256,
    )
    job = models.Job.objects.create(
        type=models.JobType.REPROCESS_FILES, state=models.JobState.COMPLETED,
        extra={"withdrawal_operation_id": str(operation.pk), "file_ids": [str(file.pk)]},
    )
    operation.phase = models.ReportWithdrawal.Phase.REBUILDING
    operation.rebuild_job = job
    operation.save(update_fields=["phase", "rebuild_job"])
    url = "/internal/report-withdrawal/status/"
    scope = {
        "operation_id": str(operation.pk), "file_id": str(file.pk),
        "identity_id": file.identity_id, "original_sha256": file.original_sha256,
    }
    settings.REPORT_WITHDRAWAL_STATUS_SECRET = ""
    assert client.post(url, scope, content_type="application/json").status_code == 404
    settings.REPORT_WITHDRAWAL_STATUS_SECRET = "fixture-withdrawal-status"
    assert client.post(url, scope, content_type="application/json").status_code == 403

    def status(**overrides):
        return client.post(
            url, {**scope, **overrides}, content_type="application/json",
            HTTP_AUTHORIZATION="Bearer fixture-withdrawal-status",
        )

    for bad_scope in (
        {"expected_job_id": str(import_job.pk)}, {"file_id": str(uuid4())},
        {"identity_id": f"identity--{uuid4()}"}, {"original_sha256": "b" * 64},
    ):
        assert status(**bad_scope).status_code == 404

    response = status()
    assert response.status_code == 200
    assert "no-store" in response.headers["Cache-Control"]
    assert response.json() == {
        **scope, "report_id": file.report_id, "rebuild_job_id": str(job.pk),
        "rebuild_job_state": "completed", "phase": "rebuilding",
        "tlp_level": "red", "graph_verified": True,
    }
    assert status(expected_job_id=str(job.pk)).json() == response.json()
    operation.refresh_from_db()
    assert operation.phase == models.ReportWithdrawal.Phase.REBUILDING
    assert operation.completed_at is None
    job.extra = {"withdrawal_operation_id": str(uuid4()), "file_ids": [str(file.pk)]}
    job.save(update_fields=["extra"])
    assert status(expected_job_id=str(job.pk)).json()["graph_verified"] is False
    job.extra["withdrawal_operation_id"] = str(operation.pk)
    job.save(update_fields=["extra"])
    with pytest.raises(NotFound):
        ReportView.get_report(file.report_id)
    assert ReportView.withdrawal_graph_is_red(file.report_id, file.identity_id)
    for public_marking in (
        marks[models.TLP_Levels.CLEAR], marks[models.TLP_Levels.GREEN],
        "marking-definition--613f2e26-407d-48c7-9eca-b8e91df99dc9",  # TLPv1 WHITE
        "marking-definition--34098fce-860f-48ae-8e50-ebd3cc5e41da",  # TLPv1 GREEN
    ):
        vertices.insert({
            "_key": "withdrawal-public-child-test", "_record_md5_hash": uuid4().hex,
            "_stixify_report_id": file.report_id, "id": f"indicator--{uuid4()}",
            "type": "indicator", "object_marking_refs": [public_marking],
        })
        assert not ReportView.withdrawal_graph_is_red(file.report_id, file.identity_id)
        assert ReportView.withdrawal_red_report_snapshot(file.report_id, file.identity_id) is None
        assert status(expected_job_id=str(job.pk)).json()["graph_verified"] is False
        vertices.delete("withdrawal-public-child-test")
        assert ReportView.withdrawal_graph_is_red(file.report_id, file.identity_id)



@pytest.mark.django_db
def test_value_and_statistics_filters_preserve_unrelated_provenance(public_import):
    from django.utils import timezone
    from stixify.web.values.statistics import _statistics_cache_key, _top10
    from stixify.web.values.views import SDOValueView

    file, _ = public_import
    other = models.File.objects.create(
        name="Unrelated file", profile=file.profile, identity=file.identity,
        tlp_level=models.TLP_Levels.CLEAR,
    )
    stix_id = f"vulnerability--{uuid4()}"
    for provenance in (file, other):
        models.ObjectValue.objects.create(
            stix_id=stix_id, type="vulnerability", knowledgebase="cve",
            values={"name": "shared fixture"}, file=provenance,
        )
    initial_cache_key = _statistics_cache_key()
    assert SDOValueView().get_queryset().filter(stix_id=stix_id).count() == 2
    begin_report_withdrawal(
        uuid4(), file.pk, identity_id=file.identity_id, original_sha256=file.original_sha256,
    )
    assert list(SDOValueView().get_queryset().filter(stix_id=stix_id).values_list("file_id", flat=True)) == [other.pk]
    assert _statistics_cache_key() != initial_cache_key
    now = timezone.now()
    from datetime import timedelta
    assert list(_top10("cve", now - timedelta(days=1), now))[0]["count"] == 1


@pytest.mark.django_db
@pytest.mark.parametrize("other_tlp, job_state", [
    (models.TLP_Levels.RED, models.JobState.COMPLETED),
    (models.TLP_Levels.AMBER, models.JobState.COMPLETED),
    (models.TLP_Levels.CLEAR, models.JobState.PENDING),
])
def test_generic_graph_detail_preserves_older_independent_copy(
    public_import, cleanup_report_graph, settings, other_tlp, job_state,
):
    from arango.client import ArangoClient
    from rest_framework.test import APIRequestFactory
    from stixify.web.graph_reads import StixifyObjectsView

    file, _ = public_import
    independent = models.File.objects.create(
        profile=file.profile, identity=file.identity, tlp_level=models.TLP_Levels.CLEAR,
    )
    other_report_id = independent.report_id
    models.Job.objects.create(file=independent, type=models.JobType.IMPORT_FILE, state=models.JobState.COMPLETED)
    foreign_identity = models.Identity.objects.create(stix={"name": "Unrelated private team", "identity_class": "organization"})
    foreign = models.File.objects.create(
        profile=file.profile, identity=foreign_identity, tlp_level=other_tlp,
    )
    models.Job.objects.create(file=foreign, type=models.JobType.IMPORT_FILE, state=job_state)
    cleanup_report_graph(file.report_id)
    cleanup_report_graph(other_report_id)
    cleanup_report_graph(foreign.report_id)
    db = ArangoClient(hosts=settings.ARANGODB_HOST_URL).db(
        settings.ARANGODB_DATABASE + "_database",
        username=settings.ARANGODB_USERNAME, password=settings.ARANGODB_PASSWORD,
    )
    edge_collection = f"{settings.ARANGODB_COLLECTION}_edge_collection"
    if not db.has_collection(edge_collection):
        db.create_collection(edge_collection, edge=True)
    vertices = db.collection(f"{settings.ARANGODB_COLLECTION}_vertex_collection")
    shared_id = f"indicator--{uuid4()}"
    private_id = f"indicator--{uuid4()}"
    for key, object_id, provenance, name, latest in (
        ("withdrawal-shared-latest", shared_id, file.report_id, "withdrawn", True),
        ("withdrawal-shared-survivor", shared_id, other_report_id, "independent copy", False),
        ("withdrawal-shared-private", shared_id, foreign.report_id, "ineligible history", False),
        ("withdrawal-exclusive", private_id, file.report_id, "withdrawn only", True),
    ):
        vertices.insert({
            "_key": key, "id": object_id, "type": "indicator", "name": name,
            "_record_md5_hash": uuid4().hex,
            "_stixify_report_id": provenance, "_is_latest": latest,
            "modified": "2026-08-01" if provenance == foreign.report_id else "2026-01-01",
        })
    db.aql.execute(
        "FOR doc IN @@view SEARCH doc.id == @id OPTIONS {waitForSync: true} RETURN doc._key",
        bind_vars={"@view": settings.VIEW_NAME, "id": shared_id},
    )
    view = StixifyObjectsView.as_view({"get": "retrieve"})
    request = APIRequestFactory().get("/")
    assert view(request, object_id=shared_id).data["name"] == "withdrawn"
    begin_report_withdrawal(
        uuid4(), file.pk, identity_id=file.identity_id, original_sha256=file.original_sha256,
    )
    assert view(request, object_id=shared_id).status_code == 404
    assert view(request, object_id=private_id).status_code == 404
    scoped_request = APIRequestFactory().get("/", {"visible_to": file.identity_id})
    assert view(scoped_request, object_id=shared_id).data["name"] == "independent copy"
    bundle = StixifyObjectsView.as_view({"get": "bundle"})
    assert [doc["name"] for doc in bundle(scoped_request, object_id=shared_id).data["objects"]] == ["independent copy"]
    assert bundle(request, object_id=private_id).data["objects"] == []
    models.ReportWithdrawal.objects.filter(file=file).update(phase=models.ReportWithdrawal.Phase.COMPLETED)
    unrelated_request = APIRequestFactory().get("/", {"visible_to": f"identity--{uuid4()}"})
    assert view(unrelated_request, object_id=private_id).status_code == 404
    assert view(unrelated_request, object_id=shared_id).data["name"] == "independent copy"


@pytest.mark.django_db
def test_stale_file_mutations_recheck_withdrawal_before_write(public_import, monkeypatch):
    from rest_framework.test import APIRequestFactory
    from stixify.web.views import FileView, ReportView

    stale_file, _ = public_import
    graph_calls = []
    monkeypatch.setattr(FileView, "get_object", lambda self: stale_file)
    monkeypatch.setattr(ReportView, "update_report", lambda *args: graph_calls.append(args))
    begin_report_withdrawal(
        uuid4(), stale_file.pk, identity_id=stale_file.identity_id, original_sha256=stale_file.original_sha256,
    )
    request_factory = APIRequestFactory()
    for method, action, body in (
        ("patch", "partial_update", {"name": "stale update"}),
        ("patch", "reprocess", {"skip_extraction": True}),
        ("delete", "destroy", {}),
    ):
        request = getattr(request_factory, method)("/", body, format="json")
        response = FileView.as_view({method: action})(request, file_id=stale_file.pk)
        assert response.status_code == 404
    assert not graph_calls
    stored = models.File.objects.get(pk=stale_file.pk)
    assert stored.tlp_level == models.TLP_Levels.RED
    assert stored.name == stale_file.name
    assert not models.Job.objects.filter(type=models.JobType.REPROCESS_FILES).exists()


@pytest.mark.django_db
def test_report_graph_deletions_lock_their_exact_provenance(public_import, monkeypatch):
    from dogesec_commons.objects.helpers import ArangoDBHelper
    from rest_framework.test import APIRequestFactory
    from stixify.web.graph_reads import StixifyObjectsView

    file, _ = public_import
    graph_calls = []
    monkeypatch.setattr(
        ArangoDBHelper, "delete_report_objects",
        lambda self, **kwargs: graph_calls.append(kwargs),
    )
    request_factory = APIRequestFactory()
    object_id = f"indicator--{uuid4()}"
    single = StixifyObjectsView.as_view({"delete": "destroy_in_report"})
    many = StixifyObjectsView.as_view({"post": "delete_multi"})
    response = single(request_factory.delete("/"), report_id=file.report_id, object_id=object_id)
    assert response.status_code == 204
    assert graph_calls == [{"report_id": file.report_id, "object_ids": [object_id]}]

    begin_report_withdrawal(
        uuid4(), file.pk, identity_id=file.identity_id, original_sha256=file.original_sha256,
    )
    assert single(request_factory.delete("/"), report_id=file.report_id, object_id=object_id).status_code == 404
    assert many(request_factory.post("/", [object_id], format="json"), report_id=file.report_id).status_code == 404
    assert len(graph_calls) == 1


@pytest.mark.django_db
def test_previously_queued_job_stops_before_extraction_when_quarantined(public_import, monkeypatch):
    from stixify.worker import process_post, tasks

    file, _ = public_import
    job = tasks.create_reprocessing_job([file.pk], {"skip_extraction": False}, dispatch=False)
    processor_calls = []
    monkeypatch.setattr(process_post, "StixifyProcessor", lambda *args, **kwargs: processor_calls.append(args))
    begin_report_withdrawal(
        uuid4(), file.pk, identity_id=file.identity_id, original_sha256=file.original_sha256,
    )
    process_post.process_post_impl(job.pk, file.pk)
    job.refresh_from_db()
    assert job.state == models.JobState.FAILED
    assert "current RED withdrawal rebuild" in job.extra["progress"]["errors"][0]["message"]
    assert not processor_calls


@pytest.mark.django_db
@pytest.mark.parametrize("expire_from", ["worker", "sweeper"])
def test_dropped_rebuild_expires_and_can_retry(public_import, monkeypatch, settings, expire_from):
    from datetime import timedelta

    from django.utils import timezone
    from stixify.web.views import ReportView
    from stixify.web.withdrawals import remove_report_withdrawal_graph, start_report_withdrawal_rebuild
    from stixify.worker import tasks

    settings.REPORT_IMPORT_QUEUE_TIMEOUT_SECONDS = 60
    file, _ = public_import
    file.txt2stix_data = {"extractions": []}
    file.save(update_fields=["txt2stix_data"])
    operation = begin_report_withdrawal(
        uuid4(), file.pk, identity_id=file.identity_id, original_sha256=file.original_sha256,
    )
    monkeypatch.setattr(ReportView, "remove_report", lambda *args, **kwargs: None)
    monkeypatch.setattr(ReportView, "withdrawal_graph_exists", lambda *_: False)
    remove_report_withdrawal_graph(operation.pk)
    dropped = start_report_withdrawal_rebuild(operation.pk)
    ordinary = models.Job.objects.create(type=models.JobType.REPROCESS_FILES)
    now = timezone.now()
    models.Job.objects.filter(pk__in=[dropped.pk, ordinary.pk]).update(
        run_datetime=now - timedelta(seconds=61),
    )
    dropped.refresh_from_db()

    if expire_from == "worker":
        assert not tasks.claim_withdrawal_rebuild(dropped, now)
    else:
        tasks.expire_pending_withdrawal_rebuilds()

    dropped.refresh_from_db()
    ordinary.refresh_from_db()
    assert dropped.state == models.JobState.FAILED
    assert dropped.completion_time is not None
    assert dropped.extra["failure"]["code"] == "withdrawal_queue_deadline_exceeded"
    assert "Retry the withdrawal" in dropped.error
    assert ordinary.state == models.JobState.PENDING
    assert not tasks.claim_withdrawal_rebuild(dropped, now)

    remove_report_withdrawal_graph(operation.pk)
    replacement = start_report_withdrawal_rebuild(operation.pk)
    assert replacement.pk != dropped.pk
    assert tasks.claim_withdrawal_rebuild(replacement, timezone.now())
    assert not tasks.claim_withdrawal_rebuild(replacement, timezone.now())
