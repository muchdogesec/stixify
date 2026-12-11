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
        file_path, "pdf", False, None, page_count=2, job_id=uuid4(), file_id=uuid4(),
    )
    with pytest.raises(PDFConversionBudgetExceeded, match="page limit"):
        parser.extract_text()
    network.__enter__.return_value.post.assert_not_called()


def test_fast_markdown_keeps_numbered_page_provenance():
    from stixify.worker.local_pdf import _split_fast_pages

    result = "{0}" + "-" * 48 + "\n\nPage one\n\n{1}" + "-" * 48 + "\n\n"
    assert _split_fast_pages(result, 2) == ["Page one", ""]
    with pytest.raises(Exception, match="inconsistent page numbers"):
        _split_fast_pages(result.replace("{1}", "{3}"), 2)
