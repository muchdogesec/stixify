"""Opt-in PDF conversion. Legacy processors remain the default for other profiles."""
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
import logging
import re
from tempfile import TemporaryDirectory, TemporaryFile
from time import monotonic, sleep
from urllib.parse import urlsplit

import requests
from file2txt.converter import Fanger
from file2txt.parsers.core import BaseParser
from file2txt.parsers.marker_file_parser import MarkerAPIError, MarkerPdfFileParser, split_marker_pages

from .pdf_fallback_budget import (
    PDFProviderBillingLimit, PDFProviderTimeout, reconcile_pdf_fallback, reserve_pdf_fallback,
)


LOCAL_PDF_CHECKPOINT_VERSION = "kreuzberg-4.10.4+datalab-fast-subset-v2"
DATALAB_CONVERT = "https://www.datalab.to/api/v1/convert"
MAX_LOCAL_BYTES = 16 * 1024 * 1024
LOCAL_CHUNK_PAGES = 48
PDF_SUBSET_EXCLUDED_KEYS = ("/Annots", "/B", "/StructParents")
MAX_LOCAL_PAGES = 600
MAX_LOCAL_SECONDS = 60
MIN_NATIVE_WORDS_WITH_IMAGES = 32
DATALAB_PAGE = re.compile(r"^\{(\d+)\}-{16,}[ \t]*$", re.MULTILINE)
TABLE_HEADING = re.compile(r"^\s*(?:table|tab\.)\s+[a-z]?\d+\b", re.IGNORECASE | re.MULTILINE)
CRITICAL_TOKEN = re.compile(
    r"\b(?:cve-\d{4}-\d{4,}|[a-f\d]{32,64}|(?:\d{1,3}\.){3}\d{1,3})\b", re.IGNORECASE,
)
HTTP_URL = re.compile(r"""\bhttps?://[^\s<>"'\[\]()]+""", re.IGNORECASE)


PDF_WORD_SEPARATOR = re.compile(r"(?<=\w)\x02(?=\w)")
UNEXPECTED_PDF_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _normalize_pdf_text(text):
    # Some embedded PDF fonts expose a visible word hyphen as U+0002.
    return PDF_WORD_SEPARATOR.sub("-", text).replace("\r\n", "\n")


def _urls(text):
    return {url.rstrip(".,;:!?") for url in HTTP_URL.findall(text)}


def _words(text):
    return Counter(re.findall(r"[a-z\d]{2,}", text.casefold()))


def _is_readable(reference, candidate):
    if UNEXPECTED_PDF_CONTROL.search(candidate):
        return False
    expected = _words(reference)
    if not expected:
        return not candidate.strip()
    actual = _words(candidate)
    if not actual:
        return False
    critical = {match.casefold() for match in CRITICAL_TOKEN.findall(reference)}
    kept = {match.casefold() for match in CRITICAL_TOKEN.findall(candidate)}
    return (
        critical <= kept and _urls(reference) <= _urls(candidate)
        and (expected & actual).total() / expected.total() >= 0.80
    )


def _has_repeated_horizontal_rules(page):
    stream = page.get_contents()
    if stream is None:
        return False
    previous = None
    rules = 0
    for operands, operator in stream.operations:
        if operator == b"m":
            previous = operands
        elif operator == b"l" and previous is not None:
            x, y = operands
            if abs(y-previous[1]) < 1 and abs(x-previous[0]) > 50:
                rules += 1
                if rules >= 3:
                    return True
            previous = operands
        elif operator in {b"re", b"c", b"v", b"y", b"h", b"S", b"n"}:
            previous = None
    return False


def _convert_local_chunk(path, reference_pages, timeout):
    from kreuzberg import ExtractionConfig, PageConfig, extract_file_sync
    references = [_normalize_pdf_text(page.extract_text() or "") for page in reference_pages]
    result = extract_file_sync(
        path, config=ExtractionConfig(
            output_format="markdown", disable_ocr=True, use_cache=False,
            pages=PageConfig(extract_pages=True), extraction_timeout_secs=timeout,
        ),
    )
    pages = {
        row["page_number"]: _normalize_pdf_text(row["content"])
        for row in (result.pages or [])
    }
    if set(pages) != set(range(1, len(references)+1)):
        return None
    return [
        pages[index] if (
            not TABLE_HEADING.search(text) and not _has_repeated_horizontal_rules(page)
            # A scanned page can have a short selectable header or footer.
            and (_words(text).total() >= MIN_NATIVE_WORDS_WITH_IMAGES or not page.images.keys())
            and _is_readable(text, pages[index])
        ) else None
        for index, (page, text) in enumerate(zip(reference_pages, references), start=1)
    ]


def local_pages(path, reference_pages):
    from pypdf import PdfWriter
    from pypdf.errors import PdfReadError

    page_count = len(reference_pages)
    if page_count > MAX_LOCAL_PAGES or path.stat().st_size > MAX_LOCAL_BYTES:
        return None
    if page_count <= LOCAL_CHUNK_PAGES:
        return _convert_local_chunk(path, reference_pages, MAX_LOCAL_SECONDS)

    deadline = monotonic() + MAX_LOCAL_SECONDS
    result = [None] * page_count
    with TemporaryDirectory(prefix="stixify-pdf-chunk-") as directory:
        chunk_path = Path(directory) / "chunk.pdf"
        for start in range(0, page_count, LOCAL_CHUNK_PAGES):
            remaining = int(deadline - monotonic())
            if remaining <= 0:
                break
            stop = min(start + LOCAL_CHUNK_PAGES, page_count)
            source_pages = reference_pages[start:stop]
            try:
                writer = PdfWriter()
                for page in source_pages:
                    writer.add_page(page, excluded_keys=PDF_SUBSET_EXCLUDED_KEYS)
                writer.write(chunk_path)
                converted = _convert_local_chunk(chunk_path, source_pages, remaining)
            except (ValueError, OSError, RuntimeError, PdfReadError) as exc:
                logging.warning("Local PDF chunk could not be converted (%s)", type(exc).__name__)
                continue
            if converted is not None:
                result[start:stop] = converted
    return result


def _split_fast_pages(markdown, page_indices, total_pages):
    markdown = markdown.replace("\r\n", "\n")
    parts = DATALAB_PAGE.split(markdown)
    if len(parts) > 1:
        indices = [int(index) for index in parts[1::2]]
        if parts[0].strip() or indices not in (page_indices, [index+1 for index in page_indices]):
            raise MarkerAPIError("Datalab Fast returned inconsistent page numbers")
        pages = [part.strip() for part in parts[2::2]]
    elif len(page_indices) == total_pages:
        pages = split_marker_pages(markdown)
    else:
        raise MarkerAPIError("Datalab Fast omitted page numbers on a partial conversion")
    if len(pages) != len(page_indices):
        raise MarkerAPIError("Datalab Fast did not return Markdown for the expected page count")
    return pages


class FastPDFParser(MarkerPdfFileParser):
    def __init__(self, *args, local, job_id, file_id, **kwargs):
        self.local = local
        self.page_indices = [i for i, page in enumerate(local) if page is None]
        self.job_id = job_id
        self.file_id = file_id
        super().__init__(*args, **kwargs)

    def extract_text(self):
        headers = {"X-Api-Key": self.api_key}
        deadline = monotonic() + 180
        from pypdf import PdfReader, PdfWriter

        with ExitStack() as stack:
            source = stack.enter_context(self.file_path.open("rb"))
            if len(self.page_indices) < len(self.local):
                # Restrict the actual upload to the pages covered by the reservation.
                reader = PdfReader(source)
                writer = PdfWriter()
                for index in self.page_indices:
                    writer.add_page(reader.pages[index], excluded_keys=PDF_SUBSET_EXCLUDED_KEYS)
                source = stack.enter_context(TemporaryFile())
                writer.write(source)
                source.seek(0)
            session = stack.enter_context(requests.Session())
            reserve_pdf_fallback(self.job_id, self.file_id, len(self.page_indices))
            response = session.post(
                DATALAB_CONVERT, headers=headers, timeout=(10, 45), allow_redirects=False,
                files={"file": (self.file_path.name, source, "application/pdf")},
                data={"mode": "fast", "output_format": "markdown", "paginate": "true",
                      "keep_pageheader_in_output": "true", "keep_pagefooter_in_output": "true"},
            )
            response.raise_for_status()
            payload = response.json()
            status_url = None
            while payload.get("status") != "complete":
                if payload.get("success") is False or payload.get("status") in {"failed", "error", "canceled"}:
                    raise MarkerAPIError("Datalab Fast could not complete the PDF")
                if deadline - monotonic() <= 3:
                    raise PDFProviderTimeout()
                if status_url is None:
                    status_url = payload["request_check_url"]
                    parsed = urlsplit(status_url)
                    if parsed.scheme != "https" or parsed.netloc not in {"www.datalab.to", "datalab.to"}:
                        raise MarkerAPIError("Datalab returned an unexpected status URL")
                sleep(2)
                remaining = deadline - monotonic()
                response = session.get(
                    status_url, headers=headers, timeout=(min(5, remaining), min(30, remaining)),
                    allow_redirects=False,
                )
                response.raise_for_status()
                payload = response.json()
            if payload.get("result_url") and not payload.get("markdown"):
                url = payload["result_url"]
                if urlsplit(url).scheme != "https":
                    raise MarkerAPIError("Datalab returned an invalid result URL")
                response = session.get(url, timeout=(5, 30))
                response.raise_for_status()
                payload = {**payload, **response.json()}

        reconcile_pdf_fallback(self.job_id, self.file_id, payload.get("page_count"))
        markdown = payload.get("markdown")
        if payload.get("success") is False or not isinstance(markdown, str) or not markdown.strip():
            raise MarkerAPIError("Datalab Fast did not produce readable Markdown")
        submitted_page_count = len(self.page_indices)
        pages = _split_fast_pages(markdown, list(range(submitted_page_count)), submitted_page_count)
        if any(not page for page in pages):
            source_pages = PdfReader(self.file_path).pages
            for index, page in zip(self.page_indices, pages):
                if not page and ((source_pages[index].extract_text() or "").strip() or source_pages[index].images.keys()):
                    raise MarkerAPIError(f"Datalab Fast omitted content from source page {index + 1}")
        self.parse_images(payload.get("images") or {})
        merged = list(self.local)
        for index, page in zip(self.page_indices, pages):
            merged[index] = page
        return merged


def convert_opted_in_pdf(processor, job_id, file_id, vision_key):
    from io import BytesIO

    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    # Page counting is required before any paid submission.
    try:
        reader = PdfReader(processor.filename)
        page_count = len(reader.pages)
    except (PdfReadError, OSError, ValueError) as exc:
        raise MarkerAPIError("Could not read the PDF. Upload an intact, unlocked PDF and retry.") from exc
    if page_count < 1:
        raise MarkerAPIError("PDF has no pages to convert")

    pages = None
    profile = processor.profile
    if profile.ignore_image_refs and profile.ignore_link_refs and not profile.extract_text_from_image:
        try:
            pages = local_pages(processor.filename, reader.pages)
        except (ValueError, OSError, RuntimeError) as exc:
            logging.warning("PDF conversion will fall back for job %s (%s)", job_id, type(exc).__name__)

    if not pages or not any(page for page in pages if page is not None):
        pages = [None] * page_count
    if None not in pages:
        output = BaseParser.join_pages(pages)
        backend = "kreuzberg-4.10.4"
    else:
        parser = FastPDFParser(
            processor.filename, "pdf", processor.profile.extract_text_from_image, vision_key,
            base_url=processor.base_url, local=pages, job_id=job_id, file_id=file_id,
        )
        try:
            output = parser.convert(processed_image_base_url=processor.processed_image_base_url)
        except requests.Timeout as exc:
            raise PDFProviderTimeout() from exc
        except requests.RequestException as exc:
            if exc.response is not None and exc.response.status_code == 402:
                raise PDFProviderBillingLimit() from None
            raise MarkerAPIError("The paid PDF conversion request failed") from exc
        for name, image in parser.images.items():
            buffer = BytesIO()
            buffer.name = name
            image.save(buffer, format="png")
            processor.md_images.append(buffer)
        backend = "kreuzberg+datalab-fast" if any(page is not None for page in pages) else "datalab-fast"

    processor.output_md = Fanger(output).defang() if processor.profile.defang else output
    processor.md_file = processor.tmpdir / f"post_md_{file_id}.md"
    processor.md_file.write_text(processor.output_md, encoding="utf-8")
    return backend
