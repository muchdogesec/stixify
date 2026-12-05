import os
import pytest
import os
from django.conf import settings
from arango.client import ArangoClient
from dogesec_commons.stixifier.models import Profile
from unittest.mock import patch

import pytest
from dogesec_commons.utils import Pagination, Ordering
from django_filters.rest_framework import DjangoFilterBackend
from django.utils import timezone
from stixify.web import models
from django.core.files.uploadedfile import SimpleUploadedFile
from dogesec_commons.objects.db_view_creator import startup_func


def pytest_sessionstart():
    client = ArangoClient(hosts=settings.ARANGODB_HOST_URL)
    sys_db = client.db(
        "_system",
        username=settings.ARANGODB_USERNAME,
        password=settings.ARANGODB_PASSWORD,
    )
    db_name: str = settings.ARANGODB_DATABASE + "_database"
    assert "test" in db_name  # dont mistakenly remove a non-test db
    sys_db.delete_database(db_name, ignore_missing=True)
    sys_db.create_database(db_name)
    db = client.db(
        db_name,
        username=settings.ARANGODB_USERNAME,
        password=settings.ARANGODB_PASSWORD,
    )
    db.create_collection("stixify_vertex_collection")
    startup_func()


@pytest.fixture
def cleanup_report_graph(settings):
    """Remove registered test reports from the graph before later fixtures query it."""
    report_ids = set()
    yield report_ids.add
    if not report_ids:
        return

    graph = ArangoClient(hosts=settings.ARANGODB_HOST_URL).db(
        settings.ARANGODB_DATABASE + "_database",
        username=settings.ARANGODB_USERNAME,
        password=settings.ARANGODB_PASSWORD,
    )
    for suffix in ("edge", "vertex"):
        graph.aql.execute(
            "FOR doc IN @@collection FILTER doc._stixify_report_id IN @report_ids "
            "REMOVE doc IN @@collection",
            bind_vars={
                "@collection": f"{settings.ARANGODB_COLLECTION}_{suffix}_collection",
                "report_ids": sorted(report_ids),
            },
        )
    graph.aql.execute(
        "FOR doc IN @@view SEARCH doc._stixify_report_id IN @report_ids "
        "OPTIONS {waitForSync: true} LIMIT 1 RETURN doc._key",
        bind_vars={"@view": settings.VIEW_NAME, "report_ids": sorted(report_ids)},
    )


@pytest.fixture
def stixifier_profile():
    profile = Profile.objects.create(
        name="test-profile",
        extractions=["pattern_host_name", "pattern_ipv4_address"],
        extract_text_from_image=False,
        defang=True,
        relationship_mode="standard",
        ai_settings_relationships=None,
        ai_settings_extractions=[],
        ai_content_check_provider=None,
        ai_create_attack_flow=False,
        id="26fce5ea-c3df-45a2-8989-0225549c704b",
        generate_pdf=True,
    )
    yield profile


@pytest.fixture
def identity():
    from dogesec_commons.identity.models import Identity
    identity, _ = Identity.objects.get_or_create(
        id="identity--c5f27ca2-a580-4fee-9bb9-753e2b563a30",
        defaults=dict(
            created=timezone.now(),
            modified=timezone.now(),
            stix=dict(
                name="dummy identity",
                identity_class="individual",
                created_by_ref="identity--9779a2db-f98c-5f4b-8d08-8ee04e02dbb5",
            ),
        ),
    )
    yield identity


@pytest.fixture
def stixify_file(stixifier_profile, identity):
    return models.File.objects.create(
        id="dcbeb240-8dd6-4892-8e9e-7b6bda30e454",
        file=SimpleUploadedFile("file.md", b"File Content", "text/markdown"),
        profile=stixifier_profile,
        mode="md",
        name="First file, not special",
        identity=identity,
    )


@pytest.fixture
def stixify_job(stixify_file):
    job = models.Job.objects.create(
        file=stixify_file, id="164716d9-85af-4a81-8f71-9168db3fadf0"
    )
    return job


@pytest.fixture(scope="session")
def api_schema():
    import schemathesis
    from stixify.asgi import application

    yield schemathesis.openapi.from_asgi("/api/schema/?format=json", application)


from stixify.web import models
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile


@pytest.fixture
def more_files(stixifier_profile, identity):
    return [
        models.File.objects.create(
            id="f3848d80-b14d-4aa6-b3a6-94bce54b217e",
            file=SimpleUploadedFile("file1.txt", b"File Content 1", "text/markdown"),
            profile=stixifier_profile,
            mode="md",
            ai_describes_incident=True,
            name="First file, special",
            identity=identity,
            admiralty_source_reliability="A",
            admiralty_information_credibility="1",
            pap_level="clear",
            txt2stix_data={"language": "en"},
        ),
        models.File.objects.create(
            id="aadbe23d-192c-488d-8ce9-96aa2613453f",
            file=SimpleUploadedFile("file2.txt", b"File Content 2", "text/markdown"),
            profile=stixifier_profile,
            mode="txt",
            ai_incident_classification=["other", "apt_group", "data_leak"],
            name="second file, not breakable",
            identity=identity,
            admiralty_source_reliability="B",
            admiralty_information_credibility="1",
            pap_level="amber",
            txt2stix_data={"language": "fr"},
        ),
        models.File.objects.create(
            id="bd5c8992-e1f2-42ef-8ad2-8003bc4fcedb",
            file=SimpleUploadedFile(
                "portable.pdf", b"File Portable 3", "application/pdf"
            ),
            profile=stixifier_profile,
            ai_describes_incident=False,
            mode="pdf",
            ai_incident_classification=["data_leak", "vulnerability"],
            name="Forth file, special, breakable",
            identity=identity,
            admiralty_source_reliability="B",
            admiralty_information_credibility="3",
            pap_level="amber",
            txt2stix_data={"language": "en"},
        ),
    ]
