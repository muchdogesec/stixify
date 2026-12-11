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


def test_partial_fast_conversion_preserves_local_pages(tmp_path, monkeypatch):
    from unittest.mock import MagicMock, Mock

    from stixify.worker import local_pdf

    file_path = tmp_path / "fixture.pdf"
    file_path.write_bytes(b"%PDF-1.4")
    monkeypatch.setenv("MARKER_API_KEY", "fixture")
    network = MagicMock()
    api = network.__enter__.return_value
    api.post.return_value.json.return_value = {
        "status": "complete",
        "success": True,
        "page_count": 1,
        "markdown": "{1}" + "-" * 48 + "\n\nScanned page",
    }
    reserve = Mock()
    reconcile = Mock()
    monkeypatch.setattr(local_pdf.requests, "Session", Mock(return_value=network))
    monkeypatch.setattr(local_pdf, "reserve_pdf_fallback", reserve)
    monkeypatch.setattr(local_pdf, "reconcile_pdf_fallback", reconcile)
    job_id, file_id = uuid4(), uuid4()
    parser = local_pdf.FastPDFParser(
        file_path, "pdf", False, None, local=["First", None, "Last"], job_id=job_id, file_id=file_id,
    )

    assert parser.extract_text() == ["First", "Scanned page", "Last"]
    assert api.post.call_args.kwargs["data"]["page_range"] == "1"
    reserve.assert_called_once_with(job_id, file_id, 1)
    reconcile.assert_called_once_with(job_id, file_id, 1)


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


@pytest.mark.parametrize("mode,opt_in,use_local", [
    ("pdf", True, True),
    ("pdf", False, False),
    ("mhtml-pdf", True, False),
])
def test_pdf_dispatch_requires_profile_opt_in(settings, monkeypatch, mode, opt_in, use_local):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from stixify.web.models import JobType
    from stixify.worker import local_pdf, process_post

    profile_id = uuid4()
    settings.LOCAL_PDF_PROFILE_IDS = {str(profile_id)} if opt_in else set()
    processor = Mock(profile=SimpleNamespace(id=profile_id))
    job = SimpleNamespace(id=uuid4(), type=JobType.IMPORT_FILE, extra={})
    file = SimpleNamespace(id=uuid4(), mode=mode)
    local = Mock(return_value="kreuzberg-4.10.4")
    monkeypatch.setattr(local_pdf, "convert_opted_in_pdf", local)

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
