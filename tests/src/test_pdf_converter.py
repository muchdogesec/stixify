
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


@pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
def test_read_csv_loads_pandas_on_demand(tmp_path, encoding):
    source = tmp_path / "report.csv"
    source.write_text("name,score\ncafé,12\n", encoding=encoding)
    assert pdf_converter.read_csv(source).to_dict("records") == [{"name": "café", "score": 12}]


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
    assert popen.call_count == 1
    assert not destination.exists()


def test_preview_retries_process_exit_with_a_fresh_workspace_and_shared_deadline(tmp_path):
    source = tmp_path / "fixture.doc"
    source.touch()
    destination = tmp_path / "report.pdf"

    timeouts = []

    def complete(command, **kwargs):
        output_dir = pdf_converter.Path(command[command.index("--outdir") + 1])
        converted = output_dir / "fixture.pdf"
        result = MagicMock()
        attempt = len(popen.call_args_list)
        converted.write_bytes(b"partial" if attempt == 1 else b"%PDF-1.4\n")
        def wait(*, timeout):
            timeouts.append(timeout)
            return 1 if attempt == 1 else 0

        result.__enter__.return_value.wait.side_effect = wait
        return result

    with (
        patch.object(pdf_converter.subprocess, "Popen", side_effect=complete) as popen,
        patch.object(pdf_converter, "monotonic", side_effect=[0, 1, 8]),
    ):
        pdf_converter.convert_with_libreoffice(source, destination)

    assert destination.read_bytes() == b"%PDF-1.4\n"
    assert timeouts == [119, 112]
    first, second = [args.args[0] for args in popen.call_args_list]
    assert first[1] != second[1]
    assert first[first.index("--outdir") + 1] != second[second.index("--outdir") + 1]
    assert list(tmp_path.glob(".stixify-preview-*")) == []


@pytest.mark.parametrize("return_code, expected_calls", [(0, 1), (1, 2)])
def test_preview_failure_never_publishes_existing_or_missing_output(tmp_path, return_code, expected_calls):
    source = tmp_path / "fixture.doc"
    source.touch()
    destination = tmp_path / "fixture.pdf"
    destination.write_bytes(b"existing")

    with patch.object(pdf_converter.subprocess, "Popen") as popen:
        popen.return_value.__enter__.return_value.wait.return_value = return_code
        with pytest.raises(pdf_converter.ConversionError):
            pdf_converter.make_conversion(source, destination)

    assert popen.call_count == expected_calls
    assert destination.read_bytes() == b"existing"


def test_preview_does_not_retry_when_the_first_exit_used_the_deadline(tmp_path):
    source = tmp_path / "fixture.doc"
    source.touch()
    destination = tmp_path / "preview.pdf"

    with (
        patch.object(pdf_converter.subprocess, "Popen") as popen,
        patch.object(pdf_converter, "monotonic", side_effect=[0, 0, 120]),
    ):
        popen.return_value.__enter__.return_value.wait.return_value = 1
        with pytest.raises(pdf_converter.ConversionError, match="exceeded 120 seconds"):
            pdf_converter.make_conversion(source, destination)

    assert popen.call_count == 1
    assert not destination.exists()
