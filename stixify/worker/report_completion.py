import logging
from uuid import UUID

import requests
from celery import shared_task
from django.conf import settings
from kombu.exceptions import OperationalError
from redis.exceptions import RedisError

from stixify.worker.celery import app

logger = logging.getLogger(__name__)


def schedule_hosted_completion(job_id):
    try:
        with app.connection_for_write(transport_options={
            "socket_connect_timeout": 0.5,
            "socket_timeout": 0.5,
            "retry_on_timeout": False,
        }) as connection:
            notify_hosted_completion.apply_async((job_id,), connection=connection, retry=False, expires=45)
    except (OperationalError, RedisError, OSError):
        logger.warning("Could not queue hosted completion notice for job %s", job_id)


@shared_task(ignore_result=True)
def notify_hosted_completion(job_id):
    base = settings.CORE_REPORT_COMPLETION_BASE_URL
    token = settings.CORE_REPORT_COMPLETION_TOKEN
    if not base or not token:
        return
    job_id = UUID(str(job_id))
    try:
        response = requests.post(
            f"{base}/_internal/report-jobs/{job_id}/completed/",
            headers={"Authorization": f"Bearer {token}"},
            timeout=(0.5, 1.5),
            allow_redirects=False,
        )
    except requests.RequestException:
        logger.warning("Could not send hosted completion notice for job %s", job_id)
        return
    if response.status_code != 204:
        logger.warning("Hosted completion notice for job %s returned HTTP %s", job_id, response.status_code)
