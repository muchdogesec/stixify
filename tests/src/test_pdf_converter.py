
import io
import os
import shutil
import tempfile
from unittest.mock import MagicMock, patch, call
import pytest
from stixify.worker.tasks import job_completed_with_error, new_task, process_post
from stixify.web import models
from dogesec_commons.stixifier.stixifier import StixifyProcessor

from stixify.worker import pdf_converter

@pytest.mark.parametrize(
    'file',
    [
        'tests/example_files/file_example_XLS_10.xls',
        'tests/example_files/file-sample_100kB.doc',
        'tests/example_files/sample.txt',
        'tests/example_files/sample.md',
        'tests/example_files/sample.png',
    ]
)
def test_make_conversion(file):
    output_path = "/tmp/outfile.pdf"
    result = pdf_converter.make_conversion(file, output_path)
    with open(output_path, 'rb') as ff:
        assert tuple(ff.read(4)) == (0x25,0x50,0x44,0x46)
    os.remove(output_path)

def test_convert_mhtml_to_pdf():
    mhtml_path = "tests/example_files/sample.mhtml"
    pdf_bytes = pdf_converter.convert_mhtml_to_pdf(mhtml_path)
    assert isinstance(pdf_bytes, bytes)
    assert pdf_bytes[:4] == b"%PDF"

@pytest.mark.parametrize(
    "failure, expected, message",
    [
        (pdf_converter.subprocess.TimeoutExpired("libreoffice", 120), pdf_converter.ConversionError, "exceeded 120 seconds"),
        (pdf_converter.SoftTimeLimitExceeded(), pdf_converter.SoftTimeLimitExceeded, None),
    ],
)
def test_interrupted_preview_terminates_office_process_group(tmp_path, failure, expected, message):
    source = tmp_path / "report.md"
    source.write_text("# Report")
    destination = tmp_path / "preview.pdf"

    with (
        patch.object(pdf_converter.subprocess, "Popen") as popen,
        patch.object(pdf_converter.os, "killpg") as killpg,
    ):
        process = popen.return_value.__enter__.return_value
        process.wait.side_effect = failure
        with pytest.raises(expected, match=message):
            pdf_converter.make_conversion(source, destination)

    assert popen.call_args.kwargs["start_new_session"] is True
    assert any(arg.startswith("-env:UserInstallation=file:") for arg in popen.call_args.args[0])
    killpg.assert_called_once_with(process.pid, pdf_converter.signal.SIGKILL)
    assert not destination.exists()
