"""Internal saved-report ingestion. Never route these files to ordinary extraction."""
import base64
from hashlib import sha256
from io import BytesIO
import json
import math
import logging
from secrets import compare_digest
from uuid import UUID

from django.conf import settings
from django.core.files.storage import default_storage
from django.core.files.base import ContentFile
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_aware
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from dogesec_commons.identity.models import Identity
from dogesec_commons.stixifier.models import Profile
from PIL import Image
from txt2stix.utils import Txt2StixData

from stixify.classifier.models import DocumentEmbedding
from stixify.classifier.utils import create_embedding_text
from stixify.worker.tasks import new_task

from .models import File, FileImage, Job, ObstractsUpload, TLP_Levels, upload_to_func
from .serializers import JobSerializer

MAX_BYTES = 48 * 1024 * 1024


def decode(asset):
    content = base64.b64decode(asset["data"], validate=True)
    if not content or sha256(content).hexdigest() != asset["sha256"]:
        raise ValueError("Invalid asset")
    return content


def unpack(payload, feed_id, post_id):
    doc = json.loads(payload)
    if doc["version"] != 1 or doc["post_id"] != str(post_id) or doc["feed_id"] != str(feed_id):
        raise ValueError("Source mismatch")
    versions = doc.setdefault("exporter_versions", {})
    if (not isinstance(versions, dict) or versions.keys() - {"txt2stix", "dogesec-commons"}
            or any(v is not None and (not isinstance(v, str) or len(v) > 128) for v in versions.values())):
        raise ValueError("Invalid exporter versions")
    published = parse_datetime(doc["published"])
    if not published or not is_aware(published) or not doc["title"].strip():
        raise ValueError("Invalid metadata")
    raw = doc["analysis"]
    if not isinstance(raw, dict) or raw.keys() - Txt2StixData.model_fields.keys():
        raise ValueError("Unsupported analysis")
    data = Txt2StixData.model_validate(raw)
    if data.extractions is None and data.content_check is None:
        raise ValueError("No saved analysis")
    markdown = decode(doc["markdown"])
    if not markdown.decode().strip():
        raise ValueError("No text")
    pdf = decode(doc["pdf"]) if doc["pdf"] else None
    if pdf and not pdf.startswith(b"%PDF-"):
        raise ValueError("Invalid PDF")
    images = {}
    if len(doc["images"]) > 128:
        raise ValueError("Too many images")
    for asset in doc["images"]:
        name = asset["name"]
        if (not name or name in images or len(name) > 256 or name in (".", "..")
                or any(c in name for c in "/\\\x00")):
            raise ValueError("Invalid image name")
        content = decode(asset)
        with Image.open(BytesIO(content)) as image:
            if image.format not in ("PNG", "JPEG", "WEBP", "GIF"):
                raise ValueError("Unsupported image")
            suffix = image.format.lower()
            image.verify()
        images[name] = (suffix, content)
    return doc, published, markdown, pdf, images


def compatible_embedding(doc, title):
    saved = doc.get("embedding")
    if not saved or saved.get("model") != "text-embedding-3-small":
        return None
    check = doc["analysis"].get("content_check") or {}
    text = create_embedding_text(title, check.get("summary", doc["summary"]), check.get("explanation"))
    vector = saved.get("vector")
    if (text and sha256(text.encode()).hexdigest() == saved.get("input_sha256")
            and isinstance(vector, list) and len(vector) == 512
            and all(isinstance(v, (float, int)) and math.isfinite(v) and abs(v) <= 1 for v in vector)):
        return DocumentEmbedding(text=text, embedding=vector)


def reserve_upload(file_id, identity, unpacked):
    # Persist the keys outside the file transaction. A lost PUT acknowledgement
    # or process exit must not strand private bytes or corrupt a concurrent retry.
    pending = ObstractsUpload()
    file = File(id=file_id, identity=identity)
    names = ["article.md"]
    if unpacked[3]:
        names.append("article.pdf")
    names.extend(f"image-{i}.{suffix}" for i, (suffix, _) in enumerate(unpacked[4].values()))
    pending.keys = [upload_to_func(file, f"{pending.pk.hex}-{name}") for name in names]
    pending.save(force_insert=True)
    return pending.pk


def discard_upload(pk):
    with transaction.atomic():
        pending = ObstractsUpload.objects.select_for_update(skip_locked=True).filter(pk=pk).first()
        if not pending:
            return
        failed = False
        for key in pending.keys:
            try:
                default_storage.delete(key)
            except Exception:
                failed = True
                logging.warning("Storage cleanup pending for Obstracts upload %s", pk)
        if not failed:
            pending.delete()


def store(file_id, profile, identity, unpacked, pending):
    doc, published, markdown, pdf, images = unpacked
    title = doc["title"][:256]
    source = f"https://app.obstracts.com/feeds/{doc['feed_id']}/posts/{doc['post_id']}"
    embedding = compatible_embedding(doc, title)
    if embedding is not None:
        embedding.pk = file_id
        embedding.save(force_insert=True)
    file = File(
        id=file_id, profile=profile, identity=identity, name=title, created=published,
        mode="pdf" if pdf else "md", mimetype="application/pdf" if pdf else "text/markdown",
        original_sha256=sha256(pdf or markdown).hexdigest(), tlp_level=TLP_Levels.AMBER_STRICT,
        sources=[source], obstracts_post_id=UUID(doc["post_id"]), labels=["obstracts"],
        txt2stix_data=doc["analysis"], summary=doc["summary"], embedding=embedding,
    )

    keys = iter(pending.keys)

    def write(field, data):
        key = next(keys)
        field.name = field.storage.save(key, ContentFile(data))
        if field.name != key:
            field.storage.delete(field.name)
            raise ValueError("Unexpected storage key")

    write(file.markdown_file, markdown)
    if pdf:
        write(file.file, pdf)
    else:
        file.file.name = file.markdown_file.name
    file.save(force_insert=True)
    for name, (_, content) in images.items():
        image = FileImage(report=file, name=name)
        write(image.file, content)
        image.save()
    return Job.objects.create(
        id=file_id, file=file,
        extra={"obstracts": {k: doc[k] for k in (
            "version", "exporter_versions", "feed_id", "post_id", "profile_id",
            "title", "publisher", "url", "published", "updated",
        )}},
    )


@csrf_exempt
@never_cache
@require_POST
def ingest(request):
    secret = settings.OBSTRACTS_CORE_SECRET
    if not secret or not settings.OBSTRACTS_IMPORT_QUEUE:
        return HttpResponse(status=404)
    if not compare_digest(request.headers.get("Authorization", "").encode(), f"Bearer {secret}".encode()):
        return HttpResponse(status=403)
    try:
        upload = request.FILES["snapshot"]
        if upload.size > MAX_BYTES:
            return HttpResponse(status=413)
        payload = upload.read()
        if sha256(payload).hexdigest() != request.POST["digest"]:
            return HttpResponse(status=409)
        file_id = UUID(request.POST["file_id"])
        post_id = UUID(request.POST["post_id"])
        feed_id = UUID(request.POST["feed_id"])
        profile = Profile.objects.get(pk=UUID(request.POST["profile_id"]))
        identity = Identity.objects.get(pk=f"identity--{UUID(request.POST['team_id'])}")
        unpacked = unpack(payload, feed_id, post_id)
    except (KeyError, TypeError, ValueError, AttributeError, OSError, Image.DecompressionBombError,
            Profile.DoesNotExist, Identity.DoesNotExist):
        return HttpResponse(status=400)

    upload_id = reserve_upload(file_id, identity, unpacked)
    try:
        with transaction.atomic():
            pending = ObstractsUpload.objects.select_for_update().get(pk=upload_id)
            # Serialize repeat deliveries for this team's identity before writing storage.
            Identity.objects.select_for_update().get(pk=identity.pk)
            job = Job.objects.select_related("file").filter(pk=file_id).first()
            if job:
                pending.delete()
                if (not job.file_id or job.file.identity_id != identity.pk or job.file.obstracts_post_id != post_id
                        or job.extra.get("snapshot_digest") != request.POST["digest"]):
                    return HttpResponse(status=409)
            else:
                if File.objects.filter(pk=file_id).exists():
                    pending.delete()
                    return HttpResponse(status=409)
                job = store(file_id, profile, identity, unpacked, pending)
                pending.delete()
                job.extra["snapshot_digest"] = request.POST["digest"]
                job.save(update_fields=["extra"])
            response = JsonResponse(JobSerializer(job, context={"request": request}).data)
    except Exception:
        discard_upload(upload_id)
        raise
    # A retried delivery can recover a lost enqueue. claim_report_import performs
    # an atomic pending -> processing transition so only one worker publishes.
    if job.state == "pending":
        new_task(job)
    return response
