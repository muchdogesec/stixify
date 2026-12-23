from datetime import timedelta
import os

from celery import Celery
from celery.schedules import crontab


app = Celery("stixify-beat")
app.config_from_object("os:environ", namespace="CELERY")

app.conf.beat_schedule = {
    "expire_pending_withdrawal_rebuilds": {
        "task": "stixify.worker.tasks.expire_pending_withdrawal_rebuilds",
        "schedule": timedelta(minutes=1),
        "options": {"expires": 60},
    },
    "reconcile_provisional_cves": {
        "task": "stixify.worker.tasks.reconcile_provisional_cves",
        "schedule": crontab(hour=3, minute=30),
    },
    "auto_refresh_statistics_data": {
        "task": "stixify.worker.tasks.auto_refresh_statistics_data",
        "schedule": timedelta(minutes=10),
    },
    "sweep_reprocess_checkpoints": {
        "task": "stixify.worker.tasks.sweep_reprocess_checkpoints",
        "schedule": timedelta(hours=1),
    },
}


if int(os.getenv("REPORT_IMPORT_QUEUE_TIMEOUT_SECONDS", "0")) > 0:
    app.conf.beat_schedule["expire_pending_report_imports"] = {
        "task": "stixify.worker.tasks.expire_pending_report_imports",
        "schedule": timedelta(minutes=1),
        "options": {"expires": 60},
    }


if os.getenv("OBSTRACTS_IMPORT_QUEUE"):
    app.conf.beat_schedule["sweep_obstracts_uploads"] = {
        "task": "stixify.worker.tasks.sweep_obstracts_uploads",
        "schedule": timedelta(minutes=15),
        "options": {"queue": os.environ["OBSTRACTS_IMPORT_QUEUE"], "expires": 900},
    }
