from datetime import UTC

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from stixify.web.models import Job, PDFConversionBudgetDay, PDFConversionReservation


class PDFConversionBudgetExceeded(Exception):
    pass


class PDFProviderBillingLimit(RuntimeError):
    def __str__(self):
        return "Paid PDF conversion has reached its provider budget. Retry later or contact support."


class PDFProviderTimeout(TimeoutError):
    def __str__(self):
        return "The PDF conversion provider did not respond before its deadline. Try again later."


@transaction.atomic
def reserve_pdf_fallback(job_id, file_id, pages):
    if pages <= 0:
        raise ValueError("A PDF conversion reservation requires a positive page count")
    Job.objects.select_for_update().only("id").get(pk=job_id)
    reservations = PDFConversionReservation.objects.filter(job_id=job_id)
    if reservations.filter(file_id=file_id).exists():
        raise PDFConversionBudgetExceeded(
            "A paid PDF conversion was already attempted for this file and job"
        )
    job_pages = reservations.aggregate(total=Sum("pages", default=0))["total"]
    if job_pages + pages > settings.LOCAL_PDF_FALLBACK_PAGES_PER_JOB:
        raise PDFConversionBudgetExceeded(
            "Paid PDF conversion would exceed the job page limit. Split the PDF into smaller files."
        )

    date = timezone.now().astimezone(UTC).date()
    day, _ = PDFConversionBudgetDay.objects.get_or_create(date=date)
    day = PDFConversionBudgetDay.objects.select_for_update().get(pk=day.pk)
    if day.reserved_pages + pages > settings.LOCAL_PDF_FALLBACK_PAGES_PER_DAY:
        raise PDFConversionBudgetExceeded(
            "Paid PDF conversion would exceed today's page limit. Retry after the daily UTC reset."
        )

    # Retain the reservation if submission times out and billing is uncertain.
    # A duplicate delivery cannot issue another paid request for the same file.
    PDFConversionReservation.objects.create(job_id=job_id, file_id=file_id, day=day, pages=pages)
    day.reserved_pages += pages
    day.save(update_fields=["reserved_pages"])


@transaction.atomic
def reconcile_pdf_fallback(job_id, file_id, billed_pages):
    if type(billed_pages) is not int or billed_pages <= 0:
        return
    Job.objects.select_for_update().only("id").get(pk=job_id)
    reservation = PDFConversionReservation.objects.get(job_id=job_id, file_id=file_id)
    if billed_pages == reservation.pages:
        return
    day = PDFConversionBudgetDay.objects.select_for_update().get(pk=reservation.day_id)
    # A provider overage is already incurred. Include it in the ledger so it
    # reduces the remaining budget and can stop later submissions.
    day.reserved_pages += billed_pages - reservation.pages
    day.save(update_fields=["reserved_pages"])
    reservation.pages = billed_pages
    reservation.save(update_fields=["pages"])
