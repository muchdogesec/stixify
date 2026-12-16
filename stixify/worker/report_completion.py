import logging
from contextlib import closing
from uuid import UUID

import requests
from arango import ArangoClient
from arango.exceptions import ArangoError
from celery import shared_task
from django.conf import settings
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from stixify.worker.celery import app

logger = logging.getLogger(__name__)
REPORT_NOTICE_STAGES = ("converting", "extracting", "publishing")


def _schedule_notice(task, job_id, value, *, expires, kind):
    try:
        with app.connection_for_write(transport_options={
            "socket_connect_timeout": 0.5,
            "socket_timeout": 0.5,
            "retry_on_timeout": False,
        }) as connection:
            task.apply_async(
                (job_id, value), connection=connection, retry=False, expires=expires,
                queue=settings.CORE_REPORT_COMPLETION_QUEUE or None,
            )
    except (OperationalError, RedisError, OSError):
        logger.warning(f"Could not queue hosted {kind} notice for job %s", job_id)


def schedule_hosted_completion(job_id, report_id):
    _schedule_notice(notify_hosted_completion, job_id, report_id, expires=45, kind="completion")


def schedule_hosted_stage(job_id, file, stage):
    team = settings.CORE_REPORT_STAGE_NOTICE_TEAM
    label = settings.CORE_REPORT_STAGE_NOTICE_LABEL
    if (
        team and label and settings.CORE_REPORT_COMPLETION_BASE_URL
        and settings.CORE_REPORT_COMPLETION_TOKEN
        and stage in REPORT_NOTICE_STAGES
        and file.identity_id == f"identity--{team}"
        and file.tlp_level == "red" and label in (file.labels or ())
    ):
        _schedule_notice(notify_hosted_stage, str(job_id), stage, expires=10, kind="stage")


def report_graph_is_visible(report_id):
    with closing(ArangoClient(hosts=settings.ARANGODB_HOST_URL, request_timeout=3)) as client:
        db = client.db(
            f"{settings.ARANGODB_DATABASE}_database",
            username=settings.ARANGODB_USERNAME,
            password=settings.ARANGODB_PASSWORD,
        )
        rows = db.aql.execute(
            """
            FOR doc IN @@view
            SEARCH doc._stixify_report_id == @report_id AND doc.id == @report_id
            OPTIONS {waitForSync: true}
            LIMIT 1
            RETURN true
            """,
            bind_vars={"@view": settings.VIEW_NAME, "report_id": report_id},
            max_runtime=2,
        )
        return bool(list(rows))


@shared_task(ignore_result=True)
def notify_hosted_completion(job_id, report_id=None):
    base = settings.CORE_REPORT_COMPLETION_BASE_URL
    token = settings.CORE_REPORT_COMPLETION_TOKEN
    if not base or not token:
        return
    job_id = UUID(str(job_id))
    try:
        if report_id and not report_graph_is_visible(report_id):
            logger.warning("Report graph is not ready for completion notice for job %s", job_id)
            return
        response = requests.post(
            f"{base}/_internal/report-jobs/{job_id}/completed/",
            headers={"Authorization": f"Bearer {token}"},
            timeout=(0.5, 1.5),
            allow_redirects=False,
        )
    except (ArangoError, requests.RequestException):
        logger.warning("Could not send hosted completion notice for job %s", job_id)
        return
    if response.status_code != 204:
        logger.warning("Hosted completion notice for job %s returned HTTP %s", job_id, response.status_code)


@shared_task(ignore_result=True)
def notify_hosted_stage(job_id, stage):
    base = settings.CORE_REPORT_COMPLETION_BASE_URL
    token = settings.CORE_REPORT_COMPLETION_TOKEN
    if not base or not token or stage not in REPORT_NOTICE_STAGES:
        return
    job_id = UUID(str(job_id))
    try:
        response = requests.post(
            f"{base}/_internal/report-jobs/{job_id}/stage/{stage}/",
            headers={"Authorization": f"Bearer {token}"},
            timeout=(0.5, 1.5),
            allow_redirects=False,
        )
    except requests.RequestException:
        logger.warning("Could not send hosted stage notice for job %s", job_id)
        return
    if response.status_code != 204:
        logger.warning("Hosted stage notice for job %s returned HTTP %s", job_id, response.status_code)
