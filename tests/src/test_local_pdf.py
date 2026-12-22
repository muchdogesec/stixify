from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from django.db import connections
import pytest

from stixify.web.models import Job, PDFConversionBudgetDay, PDFConversionReservation
from stixify.worker.local_pdf import _is_readable
from stixify.worker.pdf_fallback_budget import (
    PDFConversionBudgetExceeded,
    reconcile_pdf_fallback,
    reserve_pdf_fallback,
)


def test_local_readability_allows_formatting_but_rejects_lost_indicator():
    source = "CVE-2025-12345 affected the recorded system at 203.0.113.24"
    assert _is_readable(source, "CVE-2025-12345 affected the **recorded system** at 203.0.113.24")
    assert not _is_readable(source, "CVE-2025-12345 affected the recorded system at 203.0.113.25")
    assert not _is_readable(source, "")


def test_local_readability_preserves_http_url_paths_and_queries():
    source = "See https://example.test/Report?a=1&b=2. The report contains the full technical details."
    assert _is_readable(source, source.replace("https://example.test/Report?a=1&b=2.", "<https://example.test/Report?a=1&b=2>."))
    assert not _is_readable(source, source.replace("/Report", "/report"))
    assert not _is_readable(source, source.replace("&b=2", ""))


def test_local_scan_with_selectable_footer_requires_fallback(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from stixify.worker import local_pdf

    footer = "Quarterly report page one"
    prose = "The report contains readable technical findings. " * 9
    pages = [
        Mock(extract_text=Mock(return_value=footer), images={"scan": None}),
        Mock(extract_text=Mock(return_value=footer), images={}),
        Mock(extract_text=Mock(return_value=prose), images={"small-logo": None}),
    ]
    result = SimpleNamespace(pages=[
        {"page_number": index, "content": page.extract_text()}
        for index, page in enumerate(pages, start=1)
    ])
    monkeypatch.setattr("kreuzberg.extract_file_sync", Mock(return_value=result))
    monkeypatch.setattr(local_pdf, "_has_repeated_horizontal_rules", lambda page: False)

    assert local_pdf._convert_local_chunk(tmp_path / "fixture.pdf", pages, 60) == [
        None, footer, prose,
    ]


def test_paid_empty_scan_page_fails_without_discarding_original_page_index(tmp_path, monkeypatch):
    from unittest.mock import MagicMock, Mock

    from PIL import Image
    from pypdf import PdfReader, PdfWriter
    from stixify.worker import local_pdf

    scan = tmp_path / "scan.pdf"
    Image.new("RGB", (100, 100), "white").save(scan)
    source = tmp_path / "source.pdf"
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.add_page(PdfReader(scan).pages[0])
    writer.add_blank_page(100, 100)
    writer.write(source)
    monkeypatch.setenv("MARKER_API_KEY", "fixture")
    session = MagicMock()
    session.__enter__.return_value.post.return_value.json.return_value = {
        "status": "complete", "success": True, "page_count": 2,
        "markdown": "{0}" + "-" * 48 + "\n{1}" + "-" * 48 + "\nFinal page",
    }
    monkeypatch.setattr(local_pdf.requests, "Session", Mock(return_value=session))
    monkeypatch.setattr(local_pdf, "reserve_pdf_fallback", Mock())
    reconcile = Mock()
    monkeypatch.setattr(local_pdf, "reconcile_pdf_fallback", reconcile)
    parser = local_pdf.FastPDFParser(
        source, "pdf", False, None, local=["First", None, None], job_id=uuid4(), file_id=uuid4(),
    )

    with pytest.raises(local_pdf.MarkerAPIError, match="omitted content from source page 2"):
        parser.extract_text()
    reconcile.assert_called_once_with(parser.job_id, parser.file_id, 2)

    session.__enter__.return_value.post.return_value.json.return_value["markdown"] = (
        "{0}" + "-" * 48 + "\nScanned content\n{1}" + "-" * 48 + "\n"
    )
    assert parser.extract_text() == ["First", "Scanned content", ""]


@pytest.mark.django_db
def test_fallback_refuses_duplicate_and_enforces_per_job_limit(settings):
    settings.LOCAL_PDF_FALLBACK_PAGES_PER_JOB = 5
    settings.LOCAL_PDF_FALLBACK_PAGES_PER_DAY = 10
    job, file_id = Job.objects.create(), uuid4()
    reserve_pdf_fallback(job.id, file_id, 4)
    with pytest.raises(PDFConversionBudgetExceeded, match="already attempted"):
        reserve_pdf_fallback(job.id, file_id, 4)
    with pytest.raises(PDFConversionBudgetExceeded, match="job page limit"):
        reserve_pdf_fallback(job.id, uuid4(), 2)
    assert PDFConversionReservation.objects.count() == 1


@pytest.mark.django_db
def test_fallback_reconciles_verified_page_count(settings):
    settings.LOCAL_PDF_FALLBACK_PAGES_PER_JOB = 5
    settings.LOCAL_PDF_FALLBACK_PAGES_PER_DAY = 5
    job, file_id = Job.objects.create(), uuid4()
    reserve_pdf_fallback(job.id, file_id, 5)
    reconcile_pdf_fallback(job.id, file_id, 2)
    assert PDFConversionBudgetDay.objects.get().reserved_pages == 2
    reserve_pdf_fallback(job.id, uuid4(), 3)
    assert PDFConversionBudgetDay.objects.get().reserved_pages == 5


@pytest.mark.django_db
def test_fallback_counts_reported_overage_against_subsequent_requests(settings):
    settings.LOCAL_PDF_FALLBACK_PAGES_PER_JOB = 5
    settings.LOCAL_PDF_FALLBACK_PAGES_PER_DAY = 5
    job, file_id = Job.objects.create(), uuid4()
    reserve_pdf_fallback(job.id, file_id, 2)

    reconcile_pdf_fallback(job.id, file_id, 6)
    reconcile_pdf_fallback(job.id, file_id, 6)

    assert PDFConversionBudgetDay.objects.get().reserved_pages == 6
    assert PDFConversionReservation.objects.get().pages == 6
    with pytest.raises(PDFConversionBudgetExceeded, match="job page limit"):
        reserve_pdf_fallback(job.id, uuid4(), 1)
    with pytest.raises(PDFConversionBudgetExceeded, match="today's page limit"):
        reserve_pdf_fallback(Job.objects.create().id, uuid4(), 1)


@pytest.mark.django_db(transaction=True)
def test_concurrent_workers_cannot_exceed_daily_page_limit(settings):
    settings.LOCAL_PDF_FALLBACK_PAGES_PER_JOB = 5
    settings.LOCAL_PDF_FALLBACK_PAGES_PER_DAY = 5
    jobs = [Job.objects.create(), Job.objects.create()]
    ready = Barrier(2)

    def submit(job_id):
        try:
            ready.wait(timeout=10)
            reserve_pdf_fallback(job_id, uuid4(), 4)
            return True
        except PDFConversionBudgetExceeded:
            return False
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        accepted = list(pool.map(submit, [job.id for job in jobs]))
    assert sum(accepted) == 1
    assert PDFConversionBudgetDay.objects.get().reserved_pages == 4


def test_paid_parser_checks_the_budget_before_network_access(tmp_path, monkeypatch):
    from unittest.mock import MagicMock, Mock

    from stixify.worker import local_pdf

    file_path = tmp_path / "fixture.pdf"
    file_path.write_bytes(b"%PDF-1.4")
    monkeypatch.setenv("MARKER_API_KEY", "fixture")
    network = MagicMock()
    monkeypatch.setattr(local_pdf.requests, "Session", Mock(return_value=network))
    monkeypatch.setattr(local_pdf, "reserve_pdf_fallback", Mock(
        side_effect=PDFConversionBudgetExceeded("page limit")
    ))
    parser = local_pdf.FastPDFParser(
        file_path, "pdf", False, None, local=[None, None], job_id=uuid4(), file_id=uuid4(),
    )
    with pytest.raises(PDFConversionBudgetExceeded, match="page limit"):
        parser.extract_text()
    network.__enter__.return_value.post.assert_not_called()


def test_fast_poll_deadline_keeps_the_reservation_without_resubmitting(tmp_path, monkeypatch):
    from unittest.mock import MagicMock, Mock

    from stixify.worker import local_pdf
    from stixify.worker.pdf_fallback_budget import PDFProviderTimeout

    file_path = tmp_path / "fixture.pdf"
    file_path.write_bytes(b"%PDF-1.4")
    monkeypatch.setenv("MARKER_API_KEY", "fixture")
    network = MagicMock()
    api = network.__enter__.return_value
    api.post.return_value.json.return_value = {
        "status": "processing",
        "request_check_url": "https://www.datalab.to/status/fixture",
    }
    api.get.return_value.json.return_value = {"status": "processing"}
    reserve = Mock()
    reconcile = Mock()
    monkeypatch.setattr(local_pdf.requests, "Session", Mock(return_value=network))
    monkeypatch.setattr(local_pdf, "reserve_pdf_fallback", reserve)
    monkeypatch.setattr(local_pdf, "reconcile_pdf_fallback", reconcile)
    monkeypatch.setattr(local_pdf, "sleep", Mock())
    monkeypatch.setattr(local_pdf, "monotonic", Mock(side_effect=(0, 170, 172, 178)))

    job_id, file_id = uuid4(), uuid4()
    parser = local_pdf.FastPDFParser(
        file_path, "pdf", False, None, local=[None], job_id=job_id, file_id=file_id,
    )
    with pytest.raises(PDFProviderTimeout, match="provider did not respond"):
        parser.extract_text()

    api.post.assert_called_once()
    api.get.assert_called_once()
    reserve.assert_called_once_with(job_id, file_id, 1)
    reconcile.assert_not_called()


def test_fast_markdown_keeps_numbered_page_provenance():
    from stixify.worker.local_pdf import _split_fast_pages

    result = "{0}" + "-" * 48 + "\n\nPage one\n\n{1}" + "-" * 48 + "\n\n"
    assert _split_fast_pages(result, [0, 1], 2) == ["Page one", ""]
    with pytest.raises(Exception, match="inconsistent page numbers"):
        _split_fast_pages(result.replace("{1}", "{3}"), [0, 1], 2)



def test_partial_paid_conversion_requires_matching_source_page_numbers():
    from stixify.worker.local_pdf import _split_fast_pages

    page = "{4}" + "-" * 48 + "\n\nOriginal page five"
    assert _split_fast_pages(page, [4], 7) == ["Original page five"]
    with pytest.raises(Exception, match="omitted page numbers"):
        _split_fast_pages("Unmarked paid output", [4], 7)


def test_partial_fast_conversion_only_submits_flagged_pages(tmp_path, monkeypatch):
    from unittest.mock import MagicMock, Mock

    from pypdf import PdfReader, PdfWriter
    from stixify.worker import local_pdf

    file_path = tmp_path / "fixture.pdf"
    document = PdfWriter()
    for width in (100, 200, 300, 400):
        document.add_blank_page(width, 100)
    document.write(file_path)
    monkeypatch.setenv("MARKER_API_KEY", "fixture")
    network = MagicMock()
    api = network.__enter__.return_value

    def respond(_url, *, files, data, **_options):
        submitted = PdfReader(files["file"][1])
        assert [int(page.mediabox.width) for page in submitted.pages] == [200, 400]
        assert "page_range" not in data
        response = Mock()
        response.json.return_value = {
            "status": "complete",
            "success": True,
            "page_count": 2,
            "markdown": "{0}" + "-" * 48 + "\nScanned second\n{1}" + "-" * 48 + "\nScanned fourth",
        }
        return response

    api.post.side_effect = respond
    reserve = Mock()
    reconcile = Mock()
    monkeypatch.setattr(local_pdf.requests, "Session", Mock(return_value=network))
    monkeypatch.setattr(local_pdf, "reserve_pdf_fallback", reserve)
    monkeypatch.setattr(local_pdf, "reconcile_pdf_fallback", reconcile)
    job_id, file_id = uuid4(), uuid4()
    parser = local_pdf.FastPDFParser(
        file_path, "pdf", False, None, local=["First", None, "Third", None], job_id=job_id, file_id=file_id,
    )

    assert parser.extract_text() == ["First", "Scanned second", "Third", "Scanned fourth"]
    reserve.assert_called_once_with(job_id, file_id, 2)
    reconcile.assert_called_once_with(job_id, file_id, 2)


def test_large_document_keeps_source_page_positions_on_chunk_failure(tmp_path, monkeypatch):
    from pypdf import PdfReader, PdfWriter
    from stixify.worker import local_pdf

    original = tmp_path / "source.pdf"
    writer = PdfWriter()
    for width in (110, 120, 130, 140, 150):
        writer.add_blank_page(width=width, height=200)
    writer.write(original)
    monkeypatch.setattr(local_pdf, "LOCAL_CHUNK_PAGES", 2)

    def convert(chunk, reference, timeout):
        widths = [int(page.mediabox.width) for page in PdfReader(chunk).pages]
        assert widths == [int(page.mediabox.width) for page in reference]
        if widths == [130, 140]:
            raise RuntimeError("local parser failed")
        return [str(width) for width in widths]

    monkeypatch.setattr(local_pdf, "_convert_local_chunk", convert)
    assert local_pdf.local_pages(original, PdfReader(original).pages) == [
        "110", "120", None, None, "150",
    ]


@pytest.mark.parametrize("mode,opt_in,pilot_identity,pilot_label,use_local", [
    ("pdf", True, "", "", True),
    ("pdf", False, "", "", False),
    ("mhtml-pdf", True, "", "", False),
    ("pdf", True, "test-identity", "pdf-pilot", True),
    ("pdf", False, "test-identity", "pdf-pilot", False),
    ("pdf", True, "other-identity", "pdf-pilot", False),
    ("pdf", True, "test-identity", "pdf-pilo", False),
    ("pdf", True, "test-identity", "", False),
    ("pdf", True, "", "pdf-pilot", False),
])
def test_pdf_dispatch_requires_profile_opt_in(
    settings, monkeypatch, mode, opt_in, pilot_identity, pilot_label, use_local,
):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from stixify.web.models import JobType
    from stixify.worker import local_pdf, process_post

    profile_id = uuid4()
    settings.LOCAL_PDF_PROFILE_IDS = {str(profile_id)} if opt_in else set()
    settings.LOCAL_PDF_PILOT_IDENTITY = pilot_identity
    settings.LOCAL_PDF_PILOT_LABEL = pilot_label
    processor = Mock(profile=SimpleNamespace(id=profile_id))
    job = SimpleNamespace(id=uuid4(), type=JobType.IMPORT_FILE, extra={})
    file = SimpleNamespace(id=uuid4(), obstracts_post_id=None, mode=mode, identity_id="test-identity", labels=["pdf-pilot"])
    local = Mock(return_value="kreuzberg-4.10.4")
    monkeypatch.setattr(local_pdf, "convert_opted_in_pdf", local)
    monkeypatch.setattr(process_post, "_set_import_stage", Mock())

    process_post._process_file(processor, job, file)

    assert local.called == use_local
    assert processor.file2txt.called == (not use_local)
    processor.txt2stix.assert_called_once_with()


def test_local_preview_normalizes_mapped_hyphens_and_rejects_unmapped_controls():
    from stixify.worker.local_pdf import _normalize_pdf_text

    source = "The state-sponsored incident references CVE-2025-12345."
    assert _normalize_pdf_text("The state\x02sponsored incident references CVE\x022025-12345.") == source
    assert not _is_readable(source, source + "\x00")
    assert not _is_readable(source, source + "\x02")


@pytest.mark.parametrize("protected", [False, True])
def test_unreadable_pdf_fails_before_paid_conversion(tmp_path, monkeypatch, protected):
    from unittest.mock import Mock

    from pypdf import PdfWriter
    from stixify.worker import local_pdf

    source = tmp_path / "unreadable.pdf"
    if protected:
        writer = PdfWriter()
        writer.add_blank_page(72, 72)
        writer.encrypt("test-only-password")
        writer.write(source)
    else:
        source.write_bytes(b"%PDF-1.4\n")
    paid = Mock()
    monkeypatch.setattr(local_pdf, "FastPDFParser", paid)

    with pytest.raises(local_pdf.MarkerAPIError, match="intact, unlocked PDF"):
        local_pdf.convert_opted_in_pdf(Mock(filename=source), uuid4(), uuid4(), None)

    paid.assert_not_called()


@pytest.mark.django_db
def test_enabling_pdf_pilot_invalidates_legacy_conversion_checkpoint(stixify_file, tmp_path, settings, monkeypatch):
    from unittest.mock import Mock

    from stixify.web.models import JobState, JobType
    from stixify.worker import local_pdf, reprocess_checkpoint
    from stixify.worker.process_post import _process_file
    from txt2stix.utils import Txt2StixData

    source = tmp_path / "same.pdf"
    source.write_bytes(b"%PDF-test")
    profile = stixify_file.profile
    profile.ignore_image_refs = True
    profile.ignore_link_refs = True
    stixify_file.mode = "pdf"
    settings.REPROCESS_STAGE_CHECKPOINTS = True
    settings.LOCAL_PDF_PROFILE_IDS = {str(profile.id)}
    processor = Mock(
        filename=source, profile=profile, file2txt_mode="pdf",
        output_md="Local conversion", txt2stix_data=Txt2StixData.model_validate({}),
    )
    previous = Job.objects.create(file=stixify_file, type=JobType.REPROCESS_FILES, state=JobState.FAILED)
    legacy_fingerprint = reprocess_checkpoint.checkpoint_fingerprint(processor)
    reprocess_checkpoint.save_checkpoint(stixify_file, previous, legacy_fingerprint, "Saved legacy conversion")
    retry = Job.objects.create(file=stixify_file, type=JobType.REPROCESS_FILES)
    local_convert = Mock(return_value="kreuzberg-test")
    monkeypatch.setattr(local_pdf, "convert_opted_in_pdf", local_convert)

    new_fingerprint = _process_file(processor, retry, stixify_file)

    assert new_fingerprint != legacy_fingerprint
    local_convert.assert_called_once()
    processor.file2txt.assert_not_called()
    assert reprocess_checkpoint.load_checkpoint(stixify_file, retry, new_fingerprint)[0] == "Local conversion"



@pytest.mark.parametrize("status", [402, 500])
def test_fast_pdf_classifies_only_billing_limit(tmp_path, monkeypatch, status):
    from unittest.mock import Mock

    import requests
    from pypdf import PdfWriter
    from stixify.worker import local_pdf
    from stixify.worker.pdf_fallback_budget import PDFProviderBillingLimit

    source = tmp_path / "valid.pdf"
    writer = PdfWriter()
    writer.add_blank_page(72, 72)
    writer.write(source)
    monkeypatch.setattr(local_pdf, "local_pages", lambda *_: [None])
    processor = Mock(filename=source)
    response = requests.Response()
    response.status_code = status
    paid = Mock()
    paid.convert.side_effect = requests.HTTPError("raw provider error", response=response)
    monkeypatch.setattr(local_pdf, "FastPDFParser", lambda *args, **kwargs: paid)

    error_type = PDFProviderBillingLimit if status == 402 else local_pdf.MarkerAPIError
    with pytest.raises(error_type) as failure:
        local_pdf.convert_opted_in_pdf(processor, uuid4(), uuid4(), None)
    assert "raw provider error" not in str(failure.value)
    paid.convert.assert_called_once()
