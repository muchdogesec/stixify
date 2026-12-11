from unittest.mock import Mock
from uuid import uuid4

from kombu.exceptions import OperationalError
import pytest
from requests import ReadTimeout

from stixify.web.models import Job, JobState, JobType
from stixify.worker import report_completion, tasks


@pytest.fixture
def configured_notice(settings):
    settings.CORE_REPORT_COMPLETION_BASE_URL = "http://backend:8000"
    settings.CORE_REPORT_COMPLETION_TOKEN = "example-token"


@pytest.mark.django_db
@pytest.mark.parametrize("error", [None, "Test processing failure"])
def test_report_notice_only_runs_after_terminal_commit(
    configured_notice, monkeypatch, django_capture_on_commit_callbacks, error,
):
    job = Job.objects.create(type=JobType.REPROCESS_FILES)

    def inspect_notice(job_id):
        persisted = Job.objects.get(pk=job_id)
        assert persisted.state == (JobState.FAILED if error else JobState.COMPLETED)
        assert persisted.completion_time is not None

    schedule = Mock(side_effect=inspect_notice)
    monkeypatch.setattr(tasks, "schedule_hosted_completion", schedule)
    with django_capture_on_commit_callbacks(execute=True):
        tasks.finish_job(job.pk, error)
        tasks.finish_job(job.pk, error)
        schedule.assert_not_called()
    schedule.assert_called_once_with(str(job.pk))


@pytest.mark.django_db
@pytest.mark.parametrize("job_type,enabled", [
    (JobType.IMPORT_FILE, False),
    (JobType.BUILD_CLUSTERS, True),
])
def test_disabled_and_non_report_jobs_do_not_schedule_notices(
    configured_notice, settings, monkeypatch, django_capture_on_commit_callbacks, job_type, enabled,
):
    if not enabled:
        settings.CORE_REPORT_COMPLETION_TOKEN = ""
    job = Job.objects.create(type=job_type)
    schedule = Mock()
    monkeypatch.setattr(tasks, "schedule_hosted_completion", schedule)
    with django_capture_on_commit_callbacks(execute=True):
        tasks.finish_job(job.pk)
    schedule.assert_not_called()


def test_completion_notice_uses_bounded_authenticated_post(configured_notice, monkeypatch):
    job_id = str(uuid4())
    post = Mock(return_value=Mock(status_code=204))
    monkeypatch.setattr(report_completion.requests, "post", post)
    report_completion.notify_hosted_completion(job_id)
    post.assert_called_once_with(
        f"http://backend:8000/_internal/report-jobs/{job_id}/completed/",
        headers={"Authorization": "Bearer example-token"},
        timeout=(0.5, 1.5),
        allow_redirects=False,
    )


def test_notice_delivery_timeout_is_best_effort(configured_notice, monkeypatch):
    warning = Mock()
    monkeypatch.setattr(report_completion.logger, "warning", warning)
    monkeypatch.setattr(report_completion.requests, "post", Mock(side_effect=ReadTimeout))
    job_id = uuid4()
    report_completion.notify_hosted_completion(job_id)
    warning.assert_called_once_with("Could not send hosted completion notice for job %s", job_id)


def test_notice_queue_failure_is_best_effort(monkeypatch):
    send = Mock(side_effect=OperationalError)
    warning = Mock()
    monkeypatch.setattr(report_completion.logger, "warning", warning)
    monkeypatch.setattr(report_completion.notify_hosted_completion, "apply_async", send)
    job_id = str(uuid4())
    report_completion.schedule_hosted_completion(job_id)
    assert send.call_args.kwargs["expires"] == 45
    assert not send.call_args.kwargs["retry"]
    warning.assert_called_once_with("Could not queue hosted completion notice for job %s", job_id)
