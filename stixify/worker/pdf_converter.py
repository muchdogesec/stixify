import logging
from pathlib import Path
import os
import shutil
import signal
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
import sys
from celery.exceptions import SoftTimeLimitExceeded
from mistune import markdown
from PIL import Image


class ConversionError(Exception):
    pass


LIBREOFFICE_TIMEOUT_SECONDS = 120


def convert_with_libreoffice(input_file: Path, output_file: Path):
    deadline = monotonic() + LIBREOFFICE_TIMEOUT_SECONDS
    for attempt in range(2):
        with TemporaryDirectory(prefix=".stixify-preview-", dir=output_file.parent) as workspace:
            workspace = Path(workspace).resolve()
            command = [
                "libreoffice",
                f"-env:UserInstallation={(workspace / 'profile').as_uri()}",
                "--headless",
                "--convert-to",
                "pdf",
                "--outdir",
                str(workspace),
                str(input_file),
            ]
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, LIBREOFFICE_TIMEOUT_SECONDS)
            with subprocess.Popen(command, start_new_session=True) as process:
                try:
                    return_code = process.wait(timeout=remaining)
                except BaseException:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    raise
            if return_code:
                if attempt == 0:
                    logging.warning("LibreOffice exited with status %s; retrying the PDF preview once", return_code)
                    continue
                raise subprocess.CalledProcessError(return_code, command)

            # A failed attempt cannot leave a PDF for the next attempt to publish.
            converted_file = workspace / (input_file.stem + ".pdf")
            if not converted_file.is_file() or converted_file.stat().st_size == 0:
                raise ConversionError("LibreOffice did not produce a PDF preview")
            converted_file.replace(output_file)
            return


def read_csv(input_file: Path) -> str:
    """
    Reads the CSV file and returns its content as a pandas DataFrame. Tries multiple encodings.
    Raises an ExceptionGroup if none of the encodings work.
    """
    import pandas as pd

    encodings = ["utf-8", "utf-8-sig", "cp1252", "latin1"]
    errors: list[UnicodeDecodeError] = []

    for encoding in encodings:
        try:
            return pd.read_csv(input_file, encoding=encoding)
        except UnicodeError as exc:
            errors.append(exc)
    raise ExceptionGroup(
        f"Unable to decode {input_file!s} using any supported encoding ({encodings})",
        errors,
    )

def convert_image_to_pdf(input_file: Path, output_file: Path):
    image = Image.open(input_file).convert("RGB")
    image.save(output_file, "PDF")


def convert_csv_to_pdf(input_file: Path, output_file: Path):
    df = read_csv(input_file)
    html = df.to_html(index=False)
    temp_html = output_file.with_suffix(".step.html")
    temp_html.write_text(html, encoding="utf-8")
    convert_with_libreoffice(temp_html, output_file)
    temp_html.unlink()


def convert_md_to_pdf(input_file: Path, output_file: Path):
    html = markdown(input_file.read_text())
    temp_html = output_file.with_suffix(".step.html")
    temp_html.write_text(html, encoding="utf-8")
    convert_with_libreoffice(temp_html, output_file)
    temp_html.unlink()


def make_conversion(input_file: Path, output_file: Path):
    input_file = Path(input_file)
    output_file = Path(output_file)
    ext = input_file.suffix.lower()

    doc_formats = {".doc", ".ppt", ".xls", ".odt", ".pptx", ".xlsx"}
    pandoc_formats = {".docx", ".txt", ".html", ".htm"}
    markdown_formats = {".md", ".markdown"}
    image_formats = {".jpg", ".jpeg", ".png", ".webp"}
    csv_formats = {".csv", ".tsv"}
    doc_formats = doc_formats.union(pandoc_formats)

    try:
        if ext in doc_formats:
            convert_with_libreoffice(input_file, output_file)
        elif ext in image_formats:
            convert_image_to_pdf(input_file, output_file)
        elif ext in csv_formats:
            convert_csv_to_pdf(input_file, output_file)
        elif ext in markdown_formats:
            convert_md_to_pdf(input_file, output_file)
        elif ext == ".pdf":
            shutil.copy(input_file, output_file)
        else:
            raise ConversionError(f"Unsupported file extension: {ext}")
    except SoftTimeLimitExceeded:
        raise
    except subprocess.TimeoutExpired as error:
        raise ConversionError(
            f"PDF preview conversion exceeded {LIBREOFFICE_TIMEOUT_SECONDS} seconds."
        ) from error
    except Exception as e:
        raise ConversionError(f"failed to convert {input_file.name} to pdf: {e}") from e
    return output_file


def convert_mhtml_to_pdf(input_file: Path):
    from playwright.sync_api import sync_playwright
    input_file = Path(input_file)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        url = f"file://{input_file.resolve()}"
        page.goto(url, wait_until="domcontentloaded")
        pdf_bytes = page.pdf(format="A4", margin=dict(top='0px', bottom='0px'), tagged=True, outline=True)
        browser.close()
        return bytes(pdf_bytes)
