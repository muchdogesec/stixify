from hashlib import sha256

from django.core.management import call_command
import json
import re
import socket
import uuid
from stixify.web import models
from stixify.classifier.models import DocumentEmbedding
from stixify.web.serializers import FileSerializer, JobSerializer
from stixify.web.views import FileView, _input_size_band
import pytest
from unittest.mock import patch
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.files.base import ContentFile
import io
from datetime import timedelta
from django.utils import timezone
from stixify.web.md_helper import MarkdownImageReplacer
from tests.utils import Transport
from celery import Celery
from stixify.worker import tasks


@pytest.mark.django_db
def test_create(client, stixifier_profile, api_schema, identity):
    payload = dict(
        file=SimpleUploadedFile(name="name.pdf", content=b"file content"),
        profile_id=stixifier_profile.id,
        identity_id=identity.id,
        mode="md",
        name="Upload test",
        report_id="report--567681d6-2817-4d84-84fb-87b2f059b92e",
    )
    with (
        patch(
            "stixify.web.views.JobSerializer", side_effect=JobSerializer
        ) as mock_job_serializer_cls,
        patch("stixify.web.views.new_task") as mock_new_task,
    ):
        resp = client.post("/api/v1/files/", data=payload)
        assert resp.status_code == 201, resp.content
        job = models.Job.objects.get(pk=resp.data["id"])
        file = models.File.objects.get(pk="567681d6-2817-4d84-84fb-87b2f059b92e")
        mock_job_serializer_cls.assert_called_once_with(job, **mock_job_serializer_cls.call_args[1])
        mock_new_task.assert_called_once_with(job)
        assert job.extra["input_size_band"] == "under-1-mib"
        assert resp.data["extra"]["input_size_band"] == "under-1-mib"
        assert resp.data["file"]["id"] == "567681d6-2817-4d84-84fb-87b2f059b92e"
        assert file.original_sha256 == sha256(b"file content").hexdigest()
        assert "original_sha256" not in resp.data["file"]
        assert file.file.read() == b"file content"
        resp.wsgi_request.FILES.clear()
        api_schema['/api/v1/files/']['POST'].validate_response(Transport.get_st_response(resp))


@pytest.mark.django_db
def test_create_returns_service_unavailable_when_broker_is_offline(
    client, stixifier_profile, identity, monkeypatch,
):
    with socket.socket() as unavailable_broker:
        unavailable_broker.bind(("127.0.0.1", 0))
        broker_url = f"redis://127.0.0.1:{unavailable_broker.getsockname()[1]}/0"
        monkeypatch.setenv("CELERY_BROKER_URL", broker_url)
        # The full suite may already have a working connection in its producer pool.
        with Celery("upload-broker-outage", broker=broker_url, set_as_current=False) as app:
            @app.task(shared=False)
            def report_task(*args):
                return None

            monkeypatch.setattr(tasks, "process_post", report_task)
            response = client.post("/api/v1/files/", data={
                "file": SimpleUploadedFile("report.md", b"# Report"),
                "profile_id": stixifier_profile.id,
                "identity_id": identity.id,
                "mode": "md",
                "name": "Broker outage test",
            })

    assert response.status_code == 503, response.content
    assert response.data["code"] == "job_queue_unavailable"
    job = models.Job.objects.get()
    assert job.state == models.JobState.FAILED
    assert job.extra["failure"] == {"code": response.data["code"]}
    assert job.error == response.data["message"]
    assert job.completion_time is not None
    assert job.file_id is None


@pytest.mark.parametrize(("size_bytes", "band"), [
    (1024**2 - 1, "under-1-mib"),
    (1024**2, "1-to-10-mib"),
    (10 * 1024**2, "1-to-10-mib"),
    (10 * 1024**2 + 1, "over-10-mib"),
])
def test_input_size_band_boundaries(size_bytes, band):
    assert _input_size_band(size_bytes) == band


@pytest.mark.django_db
def test_create_with_custom_created(client, stixifier_profile, api_schema, identity):
    custom_created = "2020-05-17T12:30:00Z"
    payload = dict(
        file=SimpleUploadedFile(name="name.pdf", content=b"file content"),
        profile_id=stixifier_profile.id,
        identity_id=identity.id,
        mode="md",
        name="Upload test with custom created",
        report_id="report--567681d6-2817-4d84-84fb-87b2f059b92e",
        created=custom_created,
    )
    with (
        patch(
            "stixify.web.views.JobSerializer", side_effect=JobSerializer
        ) as mock_job_serializer_cls,
        patch("stixify.web.views.new_task") as mock_new_task,
    ):
        resp = client.post("/api/v1/files/", data=payload)
        assert resp.status_code == 201, resp.content
        file = models.File.objects.get(pk="567681d6-2817-4d84-84fb-87b2f059b92e")
        assert file.created.isoformat() == "2020-05-17T12:30:00+00:00"
        resp.wsgi_request.FILES.clear()
        api_schema['/api/v1/files/']['POST'].validate_response(Transport.get_st_response(resp))


@pytest.mark.django_db
def test_create_with_pap_level(client, stixifier_profile, api_schema, identity):
    payload = dict(
        file=SimpleUploadedFile(name="name.pdf", content=b"file content"),
        profile_id=stixifier_profile.id,
        identity_id=identity.id,
        mode="md",
        name="Upload test with PAP level",
        report_id="report--567681d6-2817-4d84-84fb-87b2f059b92e",
        pap_level="amber",
    )
    with (
        patch(
            "stixify.web.views.JobSerializer", side_effect=JobSerializer
        ) as mock_job_serializer_cls,
        patch("stixify.web.views.new_task") as mock_new_task,
    ):
        resp = client.post("/api/v1/files/", data=payload)
        assert resp.status_code == 201, resp.content
        file = models.File.objects.get(pk="567681d6-2817-4d84-84fb-87b2f059b92e")
        assert file.pap_level == "amber"
        assert resp.data["file"]["pap_level"] == "amber"
        resp.wsgi_request.FILES.clear()
        api_schema['/api/v1/files/']['POST'].validate_response(Transport.get_st_response(resp))


@pytest.mark.django_db
def test_create_without_pap_level(client, stixifier_profile, api_schema, identity):
    payload = dict(
        file=SimpleUploadedFile(name="name.pdf", content=b"file content"),
        profile_id=stixifier_profile.id,
        identity_id=identity.id,
        mode="md",
        name="Upload test without PAP level",
        report_id="report--567681d6-2817-4d84-84fb-87b2f059b92e",
    )
    with (
        patch(
            "stixify.web.views.JobSerializer", side_effect=JobSerializer
        ) as mock_job_serializer_cls,
        patch("stixify.web.views.new_task") as mock_new_task,
    ):
        resp = client.post("/api/v1/files/", data=payload)
        assert resp.status_code == 201, resp.content
        file = models.File.objects.get(pk="567681d6-2817-4d84-84fb-87b2f059b92e")
        assert file.pap_level is None
        resp.wsgi_request.FILES.clear()
        api_schema['/api/v1/files/']['POST'].validate_response(Transport.get_st_response(resp))


@pytest.mark.django_db
def test_patch_file_cannot_change_created(client, stixify_file, api_schema):
    original_created = stixify_file.created
    payload = {
        "name": "Updated name only",
        "created": "1999-01-01T00:00:00Z",
    }
    with patch("stixify.web.views.ReportView.update_report"):
        resp = client.patch(
            "/api/v1/files/dcbeb240-8dd6-4892-8e9e-7b6bda30e454/",
            data=json.dumps(payload),
            content_type="application/json",
        )

    assert resp.status_code == 200, resp.content
    file_obj = models.File.objects.get(pk="dcbeb240-8dd6-4892-8e9e-7b6bda30e454")
    assert file_obj.created == original_created, "created must not be changed via PATCH"
    api_schema['/api/v1/files/{file_id}/']['PATCH'].validate_response(
        Transport.get_st_response(resp)
    )


@pytest.mark.django_db
def test_create_mhtml_pdf(client, stixifier_profile, api_schema, identity):
    payload = dict(
        file=SimpleUploadedFile(name="name.mhtml", content=b"file content"),
        profile_id=stixifier_profile.id,
        identity_id=identity.id,
        mode="mhtml-pdf",
        name="Upload test mhtml",
        report_id="report--567681d6-2817-4d84-84fb-87b2f059b92e",
    )
    with (
        patch(
            "stixify.web.views.JobSerializer", side_effect=JobSerializer
        ) as mock_job_serializer_cls,
        patch("stixify.web.views.new_task") as mock_new_task,
        patch(
            "stixify.worker.pdf_converter.convert_mhtml_to_pdf",
            return_value=b"pdf bytes",
        ) as mock_convert_mhtml_to_pdf,
    ):
        resp = client.post("/api/v1/files/", data=payload)
        assert resp.status_code == 201, resp.content
        file = models.File.objects.get(pk="567681d6-2817-4d84-84fb-87b2f059b92e")
        assert file.original_sha256 == sha256(b"file content").hexdigest()
        assert "original_sha256" not in resp.data["file"]
        assert file.file.read() == b"file content"
        assert file.pdf_file.read() == b"pdf bytes"
        mock_convert_mhtml_to_pdf.assert_called_once()
        resp.wsgi_request.FILES.clear()
        api_schema["/api/v1/files/"]["POST"].validate_response(
            Transport.get_st_response(resp)
        )


@pytest.mark.django_db
def test_file_extractions(client, stixify_file, api_schema):
    post = models.File.objects.get(pk="dcbeb240-8dd6-4892-8e9e-7b6bda30e454")
    post.txt2stix_data = {"data": "here"}
    post.save()
    resp = client.get(
        "/api/v1/files/dcbeb240-8dd6-4892-8e9e-7b6bda30e454/extractions/",
        data=None,
        content_type="application/json",
    )
    assert resp.status_code == 200, resp.content
    assert resp.data == post.txt2stix_data
    api_schema['/api/v1/files/{file_id}/extractions/']['GET'].validate_response(Transport.get_st_response(resp))


@pytest.mark.django_db
def test_file_extractions_no_data(client, stixify_file, api_schema):
    post = models.File.objects.get(pk="dcbeb240-8dd6-4892-8e9e-7b6bda30e454")

    resp = client.get(
        "/api/v1/files/dcbeb240-8dd6-4892-8e9e-7b6bda30e454/extractions/",
        data=None,
        content_type="application/json",
    )
    assert resp.status_code == 200, resp.content
    assert resp.data == {}
    api_schema['/api/v1/files/{file_id}/extractions/']['GET'].validate_response(Transport.get_st_response(resp))


@pytest.mark.django_db
def test_file_markdown(client, stixify_file, api_schema):
    post_file = models.File.objects.get(pk="dcbeb240-8dd6-4892-8e9e-7b6bda30e454")
    post_file.markdown_file.save("markdown.md", io.StringIO("My markdown"))
    images = [
        models.FileImage.objects.create(
            report=post_file, file=SimpleUploadedFile("nb", b"f1"), name="image1"
        ),
        models.FileImage.objects.create(
            report=post_file, file=SimpleUploadedFile("na", b"f2"), name="image2"
        ),
    ]
    with (
        patch.object(
            MarkdownImageReplacer, "get_markdown", return_value="Built Markdown"
        ) as mock_get_markdown,
    ):
        resp = client.get(
            "/api/v1/files/dcbeb240-8dd6-4892-8e9e-7b6bda30e454/markdown/",
            data=None,
            content_type="application/json",
        )
        assert resp.status_code == 200, resp.content
        assert resp.headers["content-type"] == "text/markdown"
        assert resp.getvalue() == b"Built Markdown"
        mock_get_markdown.assert_called_once_with(
            "http://testserver/api/v1/files/dcbeb240-8dd6-4892-8e9e-7b6bda30e454/markdown/",
            "My markdown",
            {im.name: im.file.url for im in images},
        )
        api_schema['/api/v1/files/{file_id}/markdown/']['GET'].validate_response(Transport.get_st_response(resp))


@pytest.mark.django_db
def test_file_images(client, stixify_file, api_schema):
    post = models.File.objects.get(pk="dcbeb240-8dd6-4892-8e9e-7b6bda30e454")
    models.FileImage.objects.create(
        report=post, file=SimpleUploadedFile("nb", b"f1"), name="image1"
    )
    models.FileImage.objects.create(
        report=post, file=SimpleUploadedFile("na", b"f2"), name="image2"
    )

    resp = client.get(
        "/api/v1/files/dcbeb240-8dd6-4892-8e9e-7b6bda30e454/images/",
    )
    assert resp.status_code == 200, resp.content
    assert "images" in resp.data
    assert len(resp.data["images"]) == 2
    api_schema['/api/v1/files/{file_id}/images/']['GET'].validate_response(Transport.get_st_response(resp))


@pytest.mark.django_db
def test_file_images_no_images(client, stixify_file, api_schema):
    post = models.File.objects.get(pk="dcbeb240-8dd6-4892-8e9e-7b6bda30e454")

    resp = client.get(
        "/api/v1/files/dcbeb240-8dd6-4892-8e9e-7b6bda30e454/images/",
    )
    assert resp.status_code == 200, resp.content
    assert "images" in resp.data
    assert len(resp.data["images"]) == 0
    api_schema['/api/v1/files/{file_id}/images/']['GET'].validate_response(Transport.get_st_response(resp))


@pytest.mark.django_db
def test_retrieve_file(client, stixify_file, api_schema):
    resp = client.get(
        "/api/v1/files/dcbeb240-8dd6-4892-8e9e-7b6bda30e454/",
    )
    assert resp.status_code == 200, resp.content
    assert resp.data["id"] == "dcbeb240-8dd6-4892-8e9e-7b6bda30e454"

    resp = client.get(
        "/api/v1/files/abcdb240-8dd6-4892-8e9e-7b6bda30e454/",
    )
    assert resp.status_code == 404, resp.content
    api_schema['/api/v1/files/{file_id}/']['GET'].validate_response(Transport.get_st_response(resp))


@pytest.mark.django_db
def test_patch_file_metadata(client, stixify_file, api_schema):
    payload = {
        "name": "Updated file name",
        "labels": ["threat-report", "customer-facing"],
        "sources": ["https://example.com/report", "https://example.com/notes"],
    }
    with patch("stixify.web.views.ReportView.update_report") as mock_update_report:
        resp = client.patch(
            "/api/v1/files/dcbeb240-8dd6-4892-8e9e-7b6bda30e454/",
            data=json.dumps(payload),
            content_type="application/json",
        )


    assert resp.status_code == 200, resp.content
    assert resp.data["name"] == payload["name"]
    assert resp.data["labels"] == payload["labels"]
    assert resp.data["sources"] == payload["sources"]

    file_obj = models.File.objects.get(pk="dcbeb240-8dd6-4892-8e9e-7b6bda30e454")
    assert file_obj.name == payload["name"]
    assert file_obj.labels == payload["labels"]
    assert file_obj.sources == payload["sources"]
    mock_update_report.assert_called_once_with("report--dcbeb240-8dd6-4892-8e9e-7b6bda30e454", {'name': 'Updated file name', 'labels': ['threat-report', 'customer-facing'], 'sources': ['https://example.com/report', 'https://example.com/notes']}, file_obj.modified)
    api_schema['/api/v1/files/{file_id}/']['PATCH'].validate_response(
        Transport.get_st_response(resp)
    )


@pytest.mark.django_db
def test_list_files(client, stixify_file, more_files, api_schema):
    resp = client.get(
        "/api/v1/files/",
    )
    assert resp.status_code == 200, resp.content
    assert resp.data["total_results_count"] == 4
    assert len(resp.data["files"]) == 4
    api_schema['/api/v1/files/']['GET'].validate_response(Transport.get_st_response(resp))

@pytest.fixture()
def search_files(stixifier_profile, identity):
    files = [
        {
            "id": "a2bf2303-d38e-472a-a94b-9eeaae945ae1",
            "name": "Stixify Tool Overview for Automated CTI Extraction",
            "summary": "Overview of Stixify, a tool that automates CTI indicator extraction from files. Covers conversion to markdown, extraction profiles, STIX bundle generation, API access, and basic usage instructions.",
            "ai_incident_summary": "Technical overview of Stixify’s functionality and setup; no specific threat intelligence incidents described.",
        },
        {
            "id": "0a3214ee-39e1-4e00-8907-11cb82de6076",
            "name": "2025 Threat Landscape: Emerging Cyber Risks and Mitigation",
            "summary": "Outlines key cyber risks like data breaches and evolving threats. Emphasizes proactive security and potential business impact of cyberattacks.",
            "ai_incident_summary": "General cybersecurity analysis; not specific to any individual threat actor or campaign.",
        },
        {
            "id": "2bd196b5-cc59-491d-99ee-ed5ea2002d61",
            "name": "Local STIX Extraction from DOCX: Field Report",
            "summary": "Internal document analyzing local DOCX-based threat indicator extraction using txt2stix tools.",
            "ai_incident_summary": None,
        },
        {
            "id": "213cec34-da3b-4bcc-a049-477f1c08561e",
            "name": "Markdown-Based Intelligence Parsing Notes",
            "summary": "Preliminary notes on handling markdown files for threat intel parsing; used for internal tooling and experimentation.",
            "ai_incident_summary": None,
        },
    ]
    for file in files:
        models.File.objects.create(
            file=SimpleUploadedFile(
                "portable.pdf", b"File Portable 3", "application/pdf"
            ),
            profile=stixifier_profile,
            identity=identity,
            **file,
            mode="pdf",
        )


@pytest.mark.parametrize(
    "filters,expected_ids",
    [
        (
            None,
            [
                "f3848d80-b14d-4aa6-b3a6-94bce54b217e",
                "aadbe23d-192c-488d-8ce9-96aa2613453f",
                "bd5c8992-e1f2-42ef-8ad2-8003bc4fcedb",
                "dcbeb240-8dd6-4892-8e9e-7b6bda30e454",
            ],
        ),
        (
            dict(name="special"),
            [
                "f3848d80-b14d-4aa6-b3a6-94bce54b217e",
                "bd5c8992-e1f2-42ef-8ad2-8003bc4fcedb",
                "dcbeb240-8dd6-4892-8e9e-7b6bda30e454",
            ],
        ),
        (
            dict(name="kable"),
            [
                "aadbe23d-192c-488d-8ce9-96aa2613453f",
                "bd5c8992-e1f2-42ef-8ad2-8003bc4fcedb",
            ],
        ),
        (
            dict(ai_describes_incident="false"),
            [
                "bd5c8992-e1f2-42ef-8ad2-8003bc4fcedb",
            ],
        ),
        (
            dict(ai_describes_incident="true"),
            [
                "f3848d80-b14d-4aa6-b3a6-94bce54b217e",
            ],
        ),
        (
            dict(
                ai_incident_classification=["ransomware", "cyber_crime"],
            ),
            [],
        ),
        (
            dict(ai_incident_classification=["apt_group"]),
            [
                "aadbe23d-192c-488d-8ce9-96aa2613453f",
            ],
        ),
        (
            dict(ai_incident_classification=["data_leak", "cyber_crime"]),
            [
                "aadbe23d-192c-488d-8ce9-96aa2613453f",
                "bd5c8992-e1f2-42ef-8ad2-8003bc4fcedb",
            ],
        ),
        (
            dict(admiralty_source_reliability="A"),
            [
                "f3848d80-b14d-4aa6-b3a6-94bce54b217e",
            ],
        ),
        (
            dict(admiralty_source_reliability="B"),
            [
                "aadbe23d-192c-488d-8ce9-96aa2613453f",
                "bd5c8992-e1f2-42ef-8ad2-8003bc4fcedb",
            ],
        ),
        (
            dict(admiralty_information_credibility="1"),
            [
                "f3848d80-b14d-4aa6-b3a6-94bce54b217e",
                "aadbe23d-192c-488d-8ce9-96aa2613453f",
            ],
        ),
        (
            dict(admiralty_information_credibility="3"),
            [
                "bd5c8992-e1f2-42ef-8ad2-8003bc4fcedb",
            ],
        ),
        (
            dict(
                admiralty_source_reliability="B",
                admiralty_information_credibility="3",
            ),
            [
                "bd5c8992-e1f2-42ef-8ad2-8003bc4fcedb",
            ],
        ),
        (
            dict(pap_level="clear"),
            [
                "f3848d80-b14d-4aa6-b3a6-94bce54b217e",
            ],
        ),
        (
            dict(pap_level="amber"),
            [
                "aadbe23d-192c-488d-8ce9-96aa2613453f",
                "bd5c8992-e1f2-42ef-8ad2-8003bc4fcedb",
            ],
        ),
        (
            dict(language="en"),
            [
                "f3848d80-b14d-4aa6-b3a6-94bce54b217e",
                "bd5c8992-e1f2-42ef-8ad2-8003bc4fcedb",
            ],
        ),
        (
            dict(language="EN"),
            [
                "f3848d80-b14d-4aa6-b3a6-94bce54b217e",
                "bd5c8992-e1f2-42ef-8ad2-8003bc4fcedb",
            ],
        ),
        (
            dict(language="fr"),
            [
                "aadbe23d-192c-488d-8ce9-96aa2613453f",
            ],
        ),
    ],
)
@pytest.mark.django_db
def test_list_posts_filter(client, stixify_file, more_files, filters, expected_ids, api_schema):
    resp = client.get("/api/v1/files/", query_params=filters)
    assert resp.status_code == 200, resp.content
    assert {post["id"] for post in resp.data["files"]} == set(expected_ids)
    assert resp.data["total_results_count"] == len(expected_ids)
    api_schema['/api/v1/files/']['GET'].validate_response(Transport.get_st_response(resp))


@pytest.mark.django_db
@pytest.mark.parametrize(
    ["text", "expected_ids"],
[
  ["automated indicator extraction tool", ["a2bf2303-d38e-472a-a94b-9eeaae945ae1"]],
  ["markdown parsing AND intelligence", ["213cec34-da3b-4bcc-a049-477f1c08561e"]],
  ["data breaches OR business impact", ["0a3214ee-39e1-4e00-8907-11cb82de6076"]],
  ["local docx stix extractions", ["2bd196b5-cc59-491d-99ee-ed5ea2002d61"]],
  ["cybersecurity OR technical", ["a2bf2303-d38e-472a-a94b-9eeaae945ae1", "0a3214ee-39e1-4e00-8907-11cb82de6076"]],
  ["internal tooling markdown", ["213cec34-da3b-4bcc-a049-477f1c08561e"]],
  ["APT29 OR ransomware", []],
  ["stix AND markdown AND api", ["a2bf2303-d38e-472a-a94b-9eeaae945ae1"]],
  ["internal document", ["2bd196b5-cc59-491d-99ee-ed5ea2002d61"]],
]
)
def test_search_text(client, search_files, api_schema, text, expected_ids):
    resp = client.get("/api/v1/files/", query_params=dict(text=text))
    assert resp.status_code == 200
    assert {r['id'] for r in resp.data['files']} == set(expected_ids)


@pytest.mark.django_db
def test_file_similar_files_visible_to_passed_to_similar_posts(
    client, stixify_file, api_schema
):
    file_obj = models.File.objects.get(pk="dcbeb240-8dd6-4892-8e9e-7b6bda30e454")
    file_obj.embedding = DocumentEmbedding.objects.create(
        id=file_obj.id,
        text="seed embedding",
        embedding=[1.0] + [0.0] * 511,
    )
    file_obj.save(update_fields=["embedding"])

    visible_owner = str(file_obj.identity_id)
    hidden_owner = uuid.UUID("11111111-1111-1111-1111-111111111111")

    mocked_similar = [
        {
            "score": 0.95,
            "id": uuid.UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
            "name": "visible by owner",
            "tlp_level": models.TLP_Levels.RED,
            "owner": file_obj.identity_id,
        },
        {
            "score": 0.90,
            "id": uuid.UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
            "name": "visible by tlp",
            "tlp_level": models.TLP_Levels.GREEN,
            "owner": hidden_owner,
        },
    ]

    with patch.object(models.File, "similar_posts", return_value=mocked_similar) as mock_similar_posts:
        resp = client.get(
            f"/api/v1/files/{file_obj.id}/similar_files/",
            query_params={"visible_to": visible_owner},
        )

    assert resp.status_code == 200, resp.content
    mock_similar_posts.assert_called_once_with(visible_to={visible_owner})
    api_schema["/api/v1/files/{file_id}/similar_files/"]["GET"].validate_response(
        Transport.get_st_response(resp)
    )


@pytest.mark.django_db
def test_similar_posts_uses_annotated_cosine_distance(more_files):
    dimensions = 512
    more_files[0].embedding = DocumentEmbedding.objects.create(
        id=more_files[0].id,
        text="seed",
        embedding=[1.0] + [0.0] * (dimensions - 1),
    )
    more_files[0].save(update_fields=["embedding"])
    more_files[1].embedding = DocumentEmbedding.objects.create(
        id=more_files[1].id,
        text="same direction",
        embedding=[1.0] + [0.0] * (dimensions - 1),
    )
    more_files[1].save(update_fields=["embedding"])
    more_files[2].embedding = DocumentEmbedding.objects.create(
        id=more_files[2].id,
        text="orthogonal",
        embedding=[0.0, 1.0] + [0.0] * (dimensions - 2),
    )
    more_files[2].save(update_fields=["embedding"])

    similar = more_files[0].similar_posts()

    assert [item["id"] for item in similar] == [
        uuid.UUID(more_files[1].id),
        uuid.UUID(more_files[2].id),
    ]
    assert similar[0]["score"] == pytest.approx(1.0)
    assert similar[1]["score"] == pytest.approx(0.0)

@pytest.mark.django_db
def test_file_pdf_no_pdf(client, stixify_file, api_schema):
    resp = client.get(
        "/api/v1/files/dcbeb240-8dd6-4892-8e9e-7b6bda30e454/pdf/",
    )
    assert resp.status_code == 404, resp.content
    assert resp.headers["Content-Type"] == "application/json"
    assert b"No archived PDF for this file" in resp.content
    api_schema['/api/v1/files/{file_id}/pdf/']['GET'].validate_response(Transport.get_st_response(resp))

@pytest.mark.django_db
def test_file_pdf_with_pdf(client, stixify_file, api_schema):
    file_obj = models.File.objects.get(pk="dcbeb240-8dd6-4892-8e9e-7b6bda30e454")
    file_obj.pdf_file.save("archived.pdf", io.BytesIO(b"pdf content"))
    file_obj.save(update_fields=["pdf_file"])
    resp = client.get(
        "/api/v1/files/dcbeb240-8dd6-4892-8e9e-7b6bda30e454/pdf/",
    )
    assert resp.status_code == 200, resp.content
    assert re.match(r'attachment; filename="dcbeb240-8dd6-4892-8e9e-7b6bda30e454_archived_*[\w]*.pdf"', resp.headers["Content-Disposition"])
    assert resp.getvalue() == b"pdf content"
    api_schema['/api/v1/files/{file_id}/pdf/']['GET'].validate_response(Transport.get_st_response(resp))


@pytest.mark.django_db
@pytest.mark.parametrize("skip_extraction", [True, False])
def test_reprocess_single_file_creates_detached_job(
    client, stixify_file, api_schema, skip_extraction
):
    stixify_file.txt2stix_data = {"existing": True}
    stixify_file.save(update_fields=["txt2stix_data"])

    payload = {"skip_extraction": skip_extraction}
    if not skip_extraction:
        payload["profile_id"] = str(stixify_file.profile_id)

    with patch("stixify.worker.tasks.new_task") as mock_new_task:
        response = client.patch(
            f"/api/v1/files/{stixify_file.id}/reprocess/",
            data=json.dumps(payload),
            content_type="application/json",
        )

    assert response.status_code == 201, response.content
    job = models.Job.objects.get(pk=response.data["id"])
    assert job.file is None
    assert job.type == models.JobType.REPROCESS_FILES
    assert job.extra["skip_extraction"] is skip_extraction
    assert job.extra["file_ids"] == [str(stixify_file.id)]
    assert job.extra["progress"]["total_items"] == 1
    mock_new_task.assert_called_once_with(job)
    api_schema["/api/v1/files/{file_id}/reprocess/"]["PATCH"].validate_response(
        Transport.get_st_response(response)
    )


@pytest.mark.django_db
def test_reprocess_files_creates_one_detached_job(
    client, more_files, api_schema
):
    requested_ids = [
        str(more_files[1].id),
        str(more_files[0].id),
        str(more_files[1].id),
    ]
    with patch("stixify.worker.tasks.new_task") as mock_new_task:
        response = client.patch(
            "/api/v1/files/reprocess/",
            data=json.dumps(
                {"file_ids": requested_ids, "skip_extraction": True}
            ),
            content_type="application/json",
        )

    assert response.status_code == 201, response.content
    job = models.Job.objects.get(pk=response.data["id"])
    assert job.file is None
    assert job.extra["file_ids"] == requested_ids[:2]
    assert job.extra["progress"]["total_items"] == 2
    assert job.extra["progress"]["unprocessed_items"] == 2
    mock_new_task.assert_called_once_with(job)
    api_schema["/api/v1/files/reprocess/"]["PATCH"].validate_response(
        Transport.get_st_response(response)
    )


@pytest.mark.django_db
def test_reprocess_files_filters_identity_by_added_date(client, more_files, identity):
    now = timezone.now()
    models.File.objects.filter(pk=more_files[0].pk).update(
        added=now - timedelta(days=2)
    )
    models.File.objects.filter(pk=more_files[1].pk).update(added=now)
    models.File.objects.filter(pk=more_files[2].pk).update(
        added=now + timedelta(days=2)
    )

    with patch("stixify.worker.tasks.new_task"):
        response = client.patch(
            "/api/v1/files/reprocess/",
            data=json.dumps(
                {
                    "identity_id": str(identity.id),
                    "added_after": (now - timedelta(days=1)).isoformat(),
                    "added_before": (now + timedelta(days=1)).isoformat(),
                    "skip_extraction": True,
                }
            ),
            content_type="application/json",
        )

    assert response.status_code == 201, response.content
    assert response.data["extra"]["file_ids"] == [str(more_files[1].id)]
    assert response.data["extra"]["added_after"] == (
        now - timedelta(days=1)
    ).isoformat()


@pytest.mark.django_db
def test_reprocess_files_requires_selector(client):
    response = client.patch(
        "/api/v1/files/reprocess/",
        data=json.dumps({"skip_extraction": True}),
        content_type="application/json",
    )
    assert response.status_code == 400
    assert "non_field_errors" in json.loads(response.content)["details"]


@pytest.mark.django_db
def test_jobs_file_id_filter_includes_detached_reprocessing_job(
    client, stixify_file
):
    attached = models.Job.objects.create(file=stixify_file)
    detached = models.Job.objects.create(
        type=models.JobType.REPROCESS_FILES,
        extra={"file_ids": [str(stixify_file.id)]},
    )

    response = client.get(
        "/api/v1/jobs/", query_params={"file_id": str(stixify_file.id)}
    )

    assert response.status_code == 200, response.content
    assert {str(job["id"]) for job in response.data["jobs"]} == {
        str(attached.id),
        str(detached.id),
    }


@pytest.mark.django_db
def test_reprocess_files_rejects_unknown_file_ids(client):
    unknown_file_id = str(uuid.uuid4())
    response = client.patch(
        "/api/v1/files/reprocess/",
        data=json.dumps(
            {"file_ids": [unknown_file_id], "skip_extraction": True}
        ),
        content_type="application/json",
    )

    assert response.status_code == 400
    assert unknown_file_id in str(
        json.loads(response.content)["details"]["file_ids"]
    )


@pytest.mark.django_db
def test_reprocess_files_validates_skip_extraction_for_entire_batch(
    client, more_files
):
    more_files[1].txt2stix_data = None
    more_files[1].save(update_fields=["txt2stix_data"])

    response = client.patch(
        "/api/v1/files/reprocess/",
        data=json.dumps(
            {
                "file_ids": [str(file.id) for file in more_files[:2]],
                "skip_extraction": True,
            }
        ),
        content_type="application/json",
    )

    assert response.status_code == 400
    assert str(more_files[1].id) in str(
        json.loads(response.content)["details"]["file_ids"]
    )


@pytest.mark.django_db
def test_backfill_original_sha256_uses_retained_files_and_resumes(more_files):
    reports = list(models.File.objects.filter(pk__in=[f.pk for f in more_files]).order_by("pk"))
    first, second, third = reports
    second.original_sha256 = sha256(b"previously recorded").hexdigest()
    second.save(update_fields=["original_sha256"])

    output = io.StringIO()
    call_command("backfill_original_sha256", limit=1, stdout=output)
    assert f"Resume with --after {first.pk}" in output.getvalue()
    call_command("backfill_original_sha256", after=first.pk, limit=1)

    for report in reports:
        report.refresh_from_db()
    for report in (first, third):
        with report.file.open("rb") as original:
            assert report.original_sha256 == sha256(original.read()).hexdigest()
    assert second.original_sha256 == sha256(b"previously recorded").hexdigest()


@pytest.mark.django_db
def test_exact_matches_require_public_completed_reports_with_identical_bytes(client, more_files):
    source, candidate, same_identity = more_files
    candidate.identity = models.Identity.objects.create(
        id="identity--12345678-1234-4234-8234-123456789abc",
        stix={"name": "Other team"},
    )
    digest = sha256(b"identical original bytes").hexdigest()
    for report in more_files:
        report.original_sha256 = digest
        report.tlp_level = models.TLP_Levels.CLEAR
        report.save(update_fields=["identity", "original_sha256", "tlp_level"])
    models.Job.objects.create(file=source, state=models.JobState.COMPLETED)
    models.Job.objects.create(file=same_identity, state=models.JobState.COMPLETED)
    job = models.Job.objects.create(file=candidate)

    url = f"/api/v1/files/{source.pk}/exact_matches/"
    assert client.get(url).json() == []
    job.state = models.JobState.COMPLETED
    job.save(update_fields=["state"])
    assert client.get(url).json() == [{"id": str(candidate.pk)}]

    models.File.objects.filter(pk=candidate.pk).update(tlp_level=models.TLP_Levels.AMBER)
    assert client.get(url).json() == []
    models.File.objects.filter(pk=candidate.pk).update(
        tlp_level=models.TLP_Levels.GREEN, original_sha256=sha256(b"other bytes").hexdigest(),
    )
    assert client.get(url).json() == []
    models.File.objects.filter(pk=candidate.pk).update(original_sha256=digest)
    assert client.get(url).json() == [{"id": str(candidate.pk)}]

    models.File.objects.filter(pk=source.pk).update(tlp_level=models.TLP_Levels.RED)
    assert client.get(url).json() == []
    models.File.objects.filter(pk=source.pk).update(
        tlp_level=models.TLP_Levels.CLEAR, original_sha256=None,
    )
    assert client.get(url).json() == []


@pytest.mark.django_db
def test_exact_match_groups_return_only_submitted_public_completed_files(client, more_files, api_schema):
    first, second, third = more_files
    digest = sha256(b"same uploaded bytes").hexdigest()
    models.File.objects.filter(pk__in=[report.pk for report in more_files]).update(
        original_sha256=digest, tlp_level=models.TLP_Levels.GREEN,
    )
    for report in (first, second):
        models.Job.objects.create(file=report, state=models.JobState.COMPLETED)
    third_job = models.Job.objects.create(file=third)
    url = "/api/v1/files/exact_match_groups/"

    def submit(*ids):
        return client.post(url, data={"file_ids": [str(identifier) for identifier in ids]}, content_type="application/json")

    response = submit(first.pk, second.pk, third.pk)
    assert response.status_code == 200
    assert response.json() == {"groups": [{"file_ids": sorted([str(first.pk), str(second.pk)])}]}
    assert response["Cache-Control"] == "private, no-store"
    api_schema[url]["POST"].validate_response(Transport.get_st_response(response))

    third_job.state = models.JobState.COMPLETED
    third_job.save(update_fields=["state"])
    unknown = uuid.uuid4()
    assert submit(first.pk, second.pk, unknown).json() == response.json()
    assert submit(first.pk, second.pk, third.pk).json() == {
        "groups": [{"file_ids": sorted([str(report.pk) for report in more_files])}],
    }
    models.File.objects.filter(pk=second.pk).update(tlp_level=models.TLP_Levels.RED)
    assert submit(first.pk, second.pk).json() == {"groups": []}
    assert submit(*([first.pk] * 33)).status_code == 400


@pytest.mark.django_db
def test_similar_files_filters_candidate_owner_before_ranking(client, more_files):
    viewed, same_team, other_team, *_ = more_files
    other_team.identity = models.Identity.objects.create(
        id="identity--11111111-1111-4111-8111-111111111111",
        stix={"name": "Other team"},
    )
    for file in (viewed, same_team, other_team):
        file.tlp_level = models.TLP_Levels.RED
        file.embedding = DocumentEmbedding.objects.create(
            id=file.id,
            text="matching report",
            embedding=[1.0] + [0.0] * 511,
        )
        file.save(update_fields=["identity", "tlp_level", "embedding"])

    url = f"/api/v1/files/{viewed.id}/similar_files/"
    public_response = client.get(url)
    assert public_response.status_code == 200
    assert public_response.data == []
    team_response = client.get(url, query_params={"visible_to": viewed.identity_id})
    assert team_response.status_code == 200
    assert [item["id"] for item in team_response.data] == [str(same_team.id)]

    other_team.tlp_level = models.TLP_Levels.GREEN
    other_team.save(update_fields=["tlp_level"])
    assert [item["id"] for item in client.get(url).data] == [str(other_team.id)]
