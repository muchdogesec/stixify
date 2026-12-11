from datetime import timedelta
from functools import cache
from hashlib import file_digest, sha256
from importlib.metadata import version
import json

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Q
from django.forms.models import model_to_dict
from django.utils import timezone
from txt2stix.utils import Txt2StixData

from stixify.web.models import JobState, ReprocessCheckpoint


MAX_PAYLOAD_BYTES = 2 * 1024 * 1024
CHECKPOINT_RETENTION = timedelta(days=1)


@cache
def _stage_versions():
    return {package: version(package) for package in ("file2txt", "dogesec-commons", "txt2stix")}


def checkpoint_fingerprint(processor, *, pdf_converter_version=None):
    with processor.filename.open("rb") as source:
        digest = file_digest(source, "sha256").hexdigest()
    key = {
        "format": 1,
        "source": digest,
        "mode": processor.file2txt_mode,
        "profile_id": str(processor.profile.pk),
        "profile": model_to_dict(processor.profile),
        "input_token_limit": settings.INPUT_TOKEN_LIMIT,
        "versions": _stage_versions(),
    }
    if pdf_converter_version is not None:
        key["pdf_converter_version"] = pdf_converter_version
    return sha256(json.dumps(key, sort_keys=True, cls=DjangoJSONEncoder).encode()).hexdigest()


def load_checkpoint(file, job, fingerprint):
    checkpoint = (
        ReprocessCheckpoint.objects.filter(
            Q(job=job) | Q(job__state=JobState.FAILED),
            file=file,
            fingerprint=fingerprint,
            updated_at__gte=timezone.now() - CHECKPOINT_RETENTION,
        )
        .values_list("payload", flat=True)
        .first()
    )
    if checkpoint is None:
        return None, None
    try:
        saved = json.loads(checkpoint)
        markdown = saved["markdown"]
        if not isinstance(markdown, str):
            return None, None
    except (ValueError, KeyError, TypeError):
        return None, None
    raw_extraction = saved.get("extraction")
    try:
        extraction = Txt2StixData.model_validate(raw_extraction) if raw_extraction is not None else None
    except ValueError:
        extraction = None
    return markdown, extraction


def save_checkpoint(file, job, fingerprint, markdown, extraction=None):
    payload = json.dumps({
        "markdown": markdown,
        "extraction": extraction.model_dump(mode="json", exclude_unset=True, exclude_none=True) if extraction is not None else None,
    })
    if len(payload) > MAX_PAYLOAD_BYTES:
        return
    ReprocessCheckpoint.objects.update_or_create(
        file=file, defaults={"job": job, "fingerprint": fingerprint, "payload": payload}
    )


def delete_expired_checkpoints():
    ReprocessCheckpoint.objects.filter(
        updated_at__lt=timezone.now() - CHECKPOINT_RETENTION
    ).delete()
