import base64
from hashlib import sha256
from io import BytesIO
import json
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from PIL import Image

from stixify.web.models import File, Job

pytestmark = pytest.mark.django_db


def asset(name, content):
    return dict(name=name, sha256=sha256(content).hexdigest(), data=base64.b64encode(content).decode())


@pytest.fixture
def submit(client, settings, identity, stixifier_profile):
    settings.OBSTRACTS_CORE_SECRET = "local-only"
    settings.OBSTRACTS_IMPORT_QUEUE = "replay"
    image = BytesIO()
    Image.new("RGB", (2, 3)).save(image, format="PNG")
    doc = dict(
        version=1, exporter_versions={"txt2stix": "1.8.32"}, feed_id=str(uuid4()), post_id=str(uuid4()), profile_id=str(uuid4()),
        published="2026-01-01T00:00:00Z", updated="2026-01-02T00:00:00Z",
        title="Post", url="https://example.org/post", publisher="Example", summary=None,
        markdown=asset("article.md", b"![example](image.png)"), pdf=asset("article.pdf", b"%PDF-1.7"),
        images=[asset("image.png", image.getvalue())], analysis={"extractions": {}},
        embedding=dict(model="text-embedding-3-small", vector=[0.01] * 512,
                       input_sha256=sha256(b"Post").hexdigest()),
    )
    file_id = str(uuid4())

    def send(secret="local-only", **changes):
        payload = json.dumps({**doc, **changes}).encode()
        return client.post("/internal/obstracts/import/", {
            "file_id": file_id, "team_id": identity.id.split("--")[1],
            "profile_id": str(stixifier_profile.pk), "feed_id": doc["feed_id"],
            "post_id": doc["post_id"], "digest": sha256(payload).hexdigest(),
            "snapshot": SimpleUploadedFile("snapshot.json", payload),
        }, HTTP_AUTHORIZATION="Bearer " + secret)

    return send


def test_private_snapshot_delivery_and_retry(submit):
    with patch("stixify.web.obstracts.new_task") as enqueue:
        response = submit()
        assert response.status_code == 200, response.content
        assert submit().json()["id"] == response.json()["id"]
        assert submit(title="Changed").status_code == 409
        assert enqueue.call_count == 2
    job = Job.objects.get()
    file = File.objects.get()
    assert str(job.pk) == response.json()["id"] == str(file.pk)
    assert job.extra["obstracts"]["exporter_versions"] == {"txt2stix": "1.8.32"}
    assert job.extra["obstracts"]["version"] == 1
    assert file.tlp_level == "amber+strict"
    assert file.file.read().startswith(b"%PDF")
    assert file.images.get().name == "image.png"
    assert file.embedding.text == "Post"
    assert file.txt2stix_data == {"extractions": {}}


def test_reject_invalid_source_and_asset(submit):
    assert submit("wrong").status_code == 403
    for change in [
        {"exporter_versions": {"txt2stix": []}}, {"version": 2}, {"post_id": str(uuid4())}, {"analysis": {}},
        {"markdown": {**asset("article.md", b"text"), "sha256": "changed"}},
        {"images": [asset("../other", b"x")]}, {"pdf": asset("article.pdf", b"invalid")},
    ]:
        assert submit(**change).status_code == 400
    assert not Job.objects.exists()
    assert not File.objects.exists()


def test_no_pdf_or_compatible_embedding(submit):
    with patch("stixify.web.obstracts.new_task"):
        assert submit(pdf=None, title="Other").status_code == 200
    file = File.objects.get()
    assert file.mode == "md"
    assert file.file.read() == b"![example](image.png)"
    assert file.embedding_id is None


def test_delete_removes_copied_embedding_and_provenance(submit):
    from stixify.classifier.models import DocumentEmbedding

    with patch("stixify.web.obstracts.new_task"):
        assert submit().status_code == 200
    file = File.objects.get()
    pk = file.pk
    assert DocumentEmbedding.objects.get(pk=pk).text == "Post"
    assert Job.objects.get(pk=pk).extra["obstracts"]["title"] == "Post"
    with patch("stixify.web.views.ReportView.remove_report"):
        file.delete()
    assert not DocumentEmbedding.objects.filter(pk=pk).exists()
    assert Job.objects.get(pk=pk).extra is None


def test_lost_storage_ack_and_cleanup_retry(submit):
    from datetime import timedelta
    from django.core.files.storage import default_storage
    from django.utils import timezone
    from stixify.web.models import ObstractsUpload
    from stixify.worker.tasks import sweep_obstracts_uploads

    save = default_storage.save
    written = []

    def lose_ack(key, data):
        written.append(save(key, data))
        if len(written) == 2:
            raise OSError("lost PUT response")
        return written[-1]

    with patch.object(default_storage, "save", side_effect=lose_ack), \
            patch.object(default_storage, "delete", side_effect=OSError("storage offline")), \
            patch("stixify.web.obstracts.new_task") as enqueue:
        with pytest.raises(OSError, match="lost PUT response"):
            submit()
        enqueue.assert_not_called()
    assert not File.objects.exists() and not Job.objects.exists()
    abandoned = ObstractsUpload.objects.get()
    assert abandoned.keys[:2] == written
    assert all(default_storage.exists(key) for key in written)
    with patch("stixify.web.obstracts.new_task"):
        assert submit().status_code == 200
    sweep_obstracts_uploads.run()
    assert all(default_storage.exists(key) for key in written)
    ObstractsUpload.objects.filter(pk=abandoned.pk).update(created=timezone.now() - timedelta(hours=2))
    sweep_obstracts_uploads.run()
    assert not ObstractsUpload.objects.exists()
    assert not any(default_storage.exists(key) for key in written)
    file = File.objects.get()
    assert file.file.read().startswith(b"%PDF")
    assert file.markdown_file.read() == b"![example](image.png)"
    assert file.images.get().file.read().startswith(b"\x89PNG")


def test_imported_image_uses_expiring_private_storage_url(submit):
    from urllib.parse import parse_qs, urlsplit
    from storages.backends.s3 import S3Storage

    with patch("stixify.web.obstracts.new_task"):
        assert submit().status_code == 200
    image = File.objects.get().images.get()
    image.file.storage = S3Storage(
        bucket_name="reports", location="files", custom_domain="storage.invalid",
        endpoint_url="https://objects.invalid", access_key="test", secret_key="test",
        signature_version="s3v4", region_name="auto",
    )
    url = urlsplit(image.read_url())
    assert url.hostname == "objects.invalid"
    assert url.path == f"/reports/files/{image.file.name}"
    assert parse_qs(url.query)["X-Amz-Expires"] == ["900"]
    image.report.obstracts_post_id = None
    assert image.read_url() == image.file.url
