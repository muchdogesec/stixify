import logging
import os
from django.conf import settings
from django.db.models import Q
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.db import models
from django.contrib.postgres.fields import ArrayField
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Upper
from django.core.cache import cache
import uuid, typing
from stixify.classifier.models import Cluster, DocumentEmbedding
from django.core.exceptions import ValidationError
from datetime import UTC, datetime, timezone
from django.utils import timezone as dj_timezone
from django.core.files.uploadedfile import InMemoryUploadedFile
import stix2
from file2txt.parsers.core import BaseParser
from dogesec_commons.stixifier.models import Profile
from dogesec_commons.identity.models import Identity

from pgvector.django import CosineDistance
from stixify.classifier.utils import (
    compute_embedding_for_document,
    create_embedding_text,
)

if typing.TYPE_CHECKING:
    from .. import settings
# Create your models here.

STATISTICS_CACHE_KEY = "statistics-cache"

def validate_extractor(types, name):
    pass


class TLP_Levels(models.TextChoices):
    RED = "red"
    AMBER_STRICT = "amber+strict"
    AMBER = "amber"
    GREEN = "green"
    CLEAR = "clear"

TLP_LEVEL_STIX_ID_MAPPING = {
    TLP_Levels.RED: "marking-definition--e828b379-4e03-4974-9ac4-e53a884c97c1",
    TLP_Levels.CLEAR: "marking-definition--94868c89-83c2-464b-929b-a1a8aa3c8487",
    TLP_Levels.GREEN: "marking-definition--bab4a63c-aed9-4cf5-a766-dfca5abac2bb",
    TLP_Levels.AMBER: "marking-definition--55d920b0-5e8b-4f79-9ee9-91f868d9b421",
    TLP_Levels.AMBER_STRICT: "marking-definition--939a9414-2ddd-4d32-a0cd-375ea402b003",
}


class PAP_Levels(models.TextChoices):
    RED = "red"
    AMBER = "amber"
    GREEN = "green"
    CLEAR = "clear"
    WHITE = "white"

# https://github.com/oasis-open/cti-stix-common-objects/tree/main/extension-definition-specifications/pap-marking-definition-f8d
PAP_LEVEL_STIX_ID_MAPPING = {
    PAP_Levels.RED: "marking-definition--740d36e5-7714-4c30-961a-3ae632ceee0e",
    PAP_Levels.AMBER: "marking-definition--60f8932b-e51e-4458-b265-a2e8be9a80ab",
    PAP_Levels.GREEN: "marking-definition--c43594d1-4b11-4c59-93ab-1c9b14d53ce9",
    PAP_Levels.CLEAR: "marking-definition--ad15a0cd-55b6-4588-a14c-a66105329b92",
    PAP_Levels.WHITE: "marking-definition--a3bea94c-b469-41dc-9cfe-d6e7daba7730",
}

def create_report_id():
    return ""

def default_identity():
    return settings.STIX_IDENTITY

def default_identity():
    return settings.STIX_IDENTITY

def validate_identity(value):
    try:
        identity = stix2.Identity(**value)
        value["id"] = identity.id
    except BaseException as e:
        raise ValidationError(f"Invalid Identity: {e}")
    return True

class CommonSTIXProps(models.Model):
    name = models.CharField(max_length=256, help_text="This will be used as the `name` value of the STIX Report object generated")
    tlp_level = models.CharField(choices=TLP_Levels.choices, default=TLP_Levels.RED, help_text="This will be assigned to all SDOs and SROs created. If no value passed, `TLP:Clear` will be assigned.")
    pap_level = models.CharField(choices=PAP_Levels.choices, max_length=16, null=True, blank=True, default=None, help_text="This will be assigned to all SDOs and SROs created. If no value passed, no PAP marking will be assigned.")
    confidence = models.IntegerField(default=None, null=True)


    labels = ArrayField(base_field=models.CharField(max_length=256), default=list, help_text="These will be added to the `labels` property of the STIX Report object generated")
    identity = models.JSONField(default=default_identity, validators=[validate_identity], help_text="""This is a full STIX Identity JSON. e.g. `{"type":"identity","spec_version":"2.1","id":"identity--b1ae1a15-6f4b-431e-b990-1b9678f35e15","name":"Dummy Identity"}`. If no value is passed, [the Stixify identity object will be used](https://raw.githubusercontent.com/muchdogesec/stix4doge/refs/heads/main/objects/identity/stixify.json).""")
    created = models.DateTimeField(default=dj_timezone.now)
    modified = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


def upload_to_func(instance: 'File|FileImage', filename):
    if isinstance(instance, FileImage):
        instance = instance.report
    filename = str(instance.id) + '_' + filename
    return os.path.join(str(instance.identity.id), str(instance.report_id), filename)

def validate_file(file: InMemoryUploadedFile, mode: str):
    _, ext = os.path.splitext(file.name)
    ext = ext[1:]
    if ext not in BaseParser.PARSERS[mode][2]:
        raise ValidationError(f"Unsupported file extension `{ext}`")
    return True

class File(CommonSTIXProps):
    id = models.UUIDField(unique=True, max_length=64, primary_key=True, default=uuid.uuid4)
    added = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)
    file = models.FileField(max_length=1024, upload_to=upload_to_func)
    obstracts_post_id = models.UUIDField(null=True, editable=False)
    original_sha256 = models.CharField(max_length=64, null=True, editable=False)
    identity = models.ForeignKey(Identity, on_delete=models.CASCADE, default=None)
    profile = models.ForeignKey(Profile, on_delete=models.PROTECT)
    mimetype = models.CharField(max_length=512)
    mode = models.CharField(max_length=256)
    markdown_file = models.FileField(max_length=1024, upload_to=upload_to_func, null=True)
    pdf_file = models.FileField(max_length=1024, upload_to=upload_to_func, null=True)
    summary = models.CharField(max_length=65536, null=True, default=None)

    admiralty_source_reliability = models.CharField(
        choices=[
            ("A", "A - Completely reliable"),
            ("B", "B - Usually reliable"),
            ("C", "C - Fairly reliable"),
            ("D", "D - Not usually reliable"),
            ("E", "E - Unreliable"),
            ("F", "F - Reliability cannot be judged"),
        ],
        max_length=1,
        null=True,
        default=None,
    )
    admiralty_information_credibility = models.CharField(
        choices=[
            ("1", "1 - Confirmed by other sources"),
            ("2", "2 - Probably true"),
            ("3", "3 - Possibly true"),
            ("4", "4 - Doubtful"),
            ("5", "5 - Improbable"),
            ("6", "6 - Truth cannot be judged"),
        ],
        max_length=1,
        null=True,
        default=None,
    )
    
    # describe incident
    ai_describes_incident = models.BooleanField(default=None, null=True)
    ai_incident_summary = models.CharField(default=None, max_length=65535, null=True)
    ai_incident_classification = ArrayField(base_field=models.CharField(default=None, max_length=256, null=True), null=True, blank=True)

    txt2stix_data = models.JSONField(default=None, null=True)
    sources = ArrayField(base_field=models.CharField(default=None, max_length=256), null=True, default=None)
    embedding = models.OneToOneField(DocumentEmbedding, on_delete=models.SET_NULL, null=True)
    
    class Meta:
        indexes = [
            models.Index(
                fields=["original_sha256"],
                name="stixify_file_original_sha_idx",
                condition=models.Q(original_sha256__isnull=False),
            ),
        ]

    @property
    def report_id(self):
        return 'report--'+str(self.id)
    
    @report_id.setter
    def report_id(self, value):
        self.id = value

    def clean(self) -> None:
        validate_file(self.file, self.mode)
        return super().clean()

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            kwargs["update_fields"] = set(update_fields) | {"updated"}
        return super().save(*args, **kwargs)
    
    def __str__(self) -> str:
        return f"File(id={self.id})"
    
    @property
    def archived_pdf(self):
        if self.mode == 'pdf':
            return self.file
        return self.pdf_file
    
    @property
    def process_file(self):
        f = self.file
        if self.mode == 'mhtml-pdf':
            f = self.pdf_file
        return f.open('rb')
    
    @property
    def process_mode(self):
        if self.mode == 'mhtml-pdf':
            return 'pdf'
        return self.mode
    
    def set_txt2stix_data(self, txt2stix_data):
        from txt2stix.utils import Txt2StixData
        if txt2stix_data is None:
            return

        assert isinstance(txt2stix_data, Txt2StixData), "txt2stix_data must be an instance of Txt2StixData, got " + str(type(txt2stix_data))
        self.txt2stix_data = txt2stix_data.model_dump(
            mode="json", exclude_unset=True, exclude_none=True
        )
        if txt2stix_data.content_check:
            self.ai_describes_incident = txt2stix_data.content_check.describes_incident
            self.ai_incident_summary = txt2stix_data.content_check.explanation
            self.ai_incident_classification = (
                txt2stix_data.content_check.incident_classification
            )
            self.summary = txt2stix_data.content_check.summary

        self.save(
            update_fields=[
                "txt2stix_data",
                "ai_describes_incident",
                "ai_incident_summary",
                "ai_incident_classification",
                "summary",
            ]
        )
        
    def similar_posts(file, visible_to=None):

        if not file.embedding:
            return []

        owners = [file.identity_id] if visible_to is None else visible_to
        similar_files = (
            File.objects.exclude(pk=file.pk)
            .exclude(embedding=None)
            .filter(
                Q(tlp_level__in=[TLP_Levels.GREEN, TLP_Levels.CLEAR])
                | Q(identity_id__in=owners)
            )
            .annotate(distance=CosineDistance("embedding__embedding", file.embedding.embedding))
            .order_by("distance", "pk")[:5]
        )

        results = []
        for sfile in similar_files:
            results.append(
                {
                    "id": sfile.id,
                    "name": sfile.name,  # or get from related file
                    "score": 1 - sfile.distance,
                    "tlp_level": sfile.tlp_level,
                    "owner": sfile.identity_id,
                    "added": sfile.created,
                }
            )
        return results

    def create_embedding(file, force=False, include_non_incident=False):
        if file.obstracts_post_id:
            return
        should_embed = file.ai_describes_incident or include_non_incident
        if force or (file.embedding is None and should_embed):
            logging.info(f"creating embedding for file {file.id}")
            file.embedding, _ = DocumentEmbedding.objects.get_or_create(
                id=file.pk,
                defaults=dict(
                    text=create_embedding_text(
                        file.name, file.summary, file.ai_incident_summary
                    )
                ),
            )
            compute_embedding_for_document(file.embedding)
            logging.info(f"created embedding for file {file.id}")
            file.save(update_fields=["embedding"])


@receiver(post_delete, sender=File)
def remove_reports_on_delete(sender, instance: File, **kwargs):
    from .views import ReportView
    if instance.obstracts_post_id:
        ReportView.remove_report(instance.report_id, imported=True)
        # File owns the copied vector but the FK points from File to the vector.
        # Django also detaches jobs, which would otherwise retain the source URL and title.
        if instance.embedding_id == instance.pk:
            DocumentEmbedding.objects.filter(pk=instance.pk).delete()
        Job.objects.filter(pk=instance.pk, file__isnull=True).update(extra=None, error=None)
    else:
        ReportView.remove_report(instance.report_id)


class FileImage(models.Model):
    report = models.ForeignKey(File, related_name='images', on_delete=models.CASCADE)
    file = models.ImageField(upload_to=upload_to_func, max_length=1024)
    name = models.CharField(max_length=256)

    def read_url(self):
        # Custom-domain URLs are unsigned and cannot read a private R2 bucket.
        # Sign only on demand, never as part of the saved Markdown or graph.
        if self.report.obstracts_post_id:
            from storages.backends.s3 import S3Storage

            storage = self.file.storage
            if isinstance(storage, S3Storage):
                key = "/".join(filter(None, (storage.location.strip("/"), self.file.name)))
                return storage.connection.meta.client.generate_presigned_url(
                    "get_object", Params={"Bucket": storage.bucket_name, "Key": key}, ExpiresIn=900,
                )
        return self.file.url


class JobState(models.TextChoices):
    PENDING = "pending"
    PROCESSING = "processing"
    FAILED = "failed"
    COMPLETED = "completed"
    CANCELED = "canceled"

class JobType(models.TextChoices):
    IMPORT_FILE = "import-file"
    REPROCESS_FILES = "reprocess-files"
    SYNC_KNOWLEDGEBASE = "sync-knowledgebase"
    BUILD_CLUSTERS = "build-clusters"
    BUILD_EMBEDDINGS = "build-embeddings"


class Job(models.Model):
    file = models.ForeignKey(File, on_delete=models.SET_NULL, null=True)
    type = models.CharField(max_length=64, choices=JobType.choices, default=JobType.IMPORT_FILE)
    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    state = models.CharField(choices=JobState.choices, max_length=20, default=JobState.PENDING)
    extra = models.JSONField(default=None, null=True)
    error = models.CharField(max_length=65536, null=True)
    run_datetime = models.DateTimeField(auto_now_add=True)
    completion_time = models.DateTimeField(null=True, default=None)

    def save(self, *args, **kwargs) -> None:
        return super().save(*args, **kwargs)
    
    @property
    def profile(self):
        return self.file.profile

class ReprocessCheckpoint(models.Model):
    file = models.OneToOneField(File, on_delete=models.CASCADE, primary_key=True)
    job = models.ForeignKey(Job, on_delete=models.CASCADE)
    fingerprint = models.CharField(max_length=64)
    payload = models.TextField()
    updated_at = models.DateTimeField(auto_now=True, db_index=True)


DEFAULT_DT = datetime(1970, 1, 1, tzinfo=UTC)

class ObjectValue(models.Model):
    """Store extracted values from STIX objects for efficient querying."""
    
    stix_id = models.CharField(max_length=256, db_index=True)
    type = models.CharField(max_length=256)
    knowledgebase = models.CharField(max_length=64, null=True, blank=True)
    values = models.JSONField()
    file = models.ForeignKey(File, on_delete=models.CASCADE, related_name='object_values')
    created = models.DateTimeField(default=DEFAULT_DT, null=False)
    modified = models.DateTimeField(default=DEFAULT_DT, null=False)
    is_dupe = models.BooleanField(default=False)
    values_concat = models.GeneratedField(
        expression=models.Func(models.F("values"), function="jsonb_values_concat"),
        output_field=models.TextField(),
        db_persist=True,
        null=True,
        blank=True,
    )
    values_list = models.GeneratedField(
        expression=models.Func(models.F("values"), function="jsonb_values_list"),
        output_field=ArrayField(base_field=models.TextField()),
        db_persist=True, null=True, blank=True,
    )
    values_sort = models.GeneratedField(
        expression=models.Func(models.F("values"), models.functions.Cast(models.F('id'), models.TextField()), function="jsonb_sort_value"),
        output_field=models.CharField(max_length=48),
        db_persist=True, null=True, blank=True,
    )

    class Meta:
        unique_together = [('stix_id', 'file')]
        indexes = [
            models.Index(fields=['stix_id'], name='stixify_ov_canonical_stix_idx', condition=models.Q(is_dupe=False)),
            models.Index(fields=['type', 'stix_id'], name='stixify_ov_type_stix_idx', condition=models.Q(is_dupe=False)),
            models.Index(fields=['created', 'knowledgebase'], name='stixify_ov_kbase_c_idx', condition=models.Q(is_dupe=False)),
            models.Index(fields=['modified', 'knowledgebase'], name='stixify_ov_kbase_m_idx', condition=models.Q(is_dupe=False)),
            models.Index(fields=['created', 'type'], name='stixify_ov_created_type_idx', condition=models.Q(is_dupe=False)),
            models.Index(fields=['modified', 'type'], name='stixify_ov_modified_type_idx', condition=models.Q(is_dupe=False)),
            models.Index(KeyTextTransform('kb_type', 'values'), 'type', name='stixify_ov_kb_type_idx', condition=models.Q(is_dupe=False)),
            models.Index('created', Upper(KeyTextTransform('kb_id', 'values')), 'type', name='stixify_ov_kb_id_cidx', condition=models.Q(is_dupe=False)),
            models.Index('modified', Upper(KeyTextTransform('kb_id', 'values')), 'type', name='stixify_ov_kb_id_midx', condition=models.Q(is_dupe=False)),
            models.Index('values_sort', 'id', 'type', name='stixify_ov_values_concat_idx', condition=models.Q(is_dupe=False)),
            models.Index('values_sort', 'id', 'knowledgebase', name='stixify_ov_values_c_kbidx', condition=models.Q(is_dupe=False)),
            models.Index(fields=['file_id', 'knowledgebase'], name='stixify_ov_kb_stats'),
        ]

    def __str__(self) -> str:
        return f"ObjectValue(stix_id={self.stix_id}, type={self.type})"


class PDFConversionBudgetDay(models.Model):
    date = models.DateField(primary_key=True)
    reserved_pages = models.PositiveIntegerField(default=0)


class PDFConversionReservation(models.Model):
    job_id = models.UUIDField()
    file_id = models.UUIDField()
    day = models.ForeignKey(PDFConversionBudgetDay, on_delete=models.PROTECT)
    pages = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["job_id", "file_id"], name="unique_pdf_conversion_attempt",
            ),
        ]


class ObstractsUpload(models.Model):
    """Object keys reserved before an import transaction starts writing files."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created = models.DateTimeField(auto_now_add=True, db_index=True)
    keys = models.JSONField()


class ReportWithdrawal(models.Model):
    class Phase(models.TextChoices):
        QUARANTINED = "quarantined"
        GRAPH_REMOVED = "graph_removed"
        REBUILDING = "rebuilding"
        COMPLETED = "completed"

    id = models.UUIDField(primary_key=True)
    file = models.OneToOneField(File, on_delete=models.CASCADE)
    identity_id = models.CharField(max_length=64)
    original_sha256 = models.CharField(max_length=64)
    phase = models.CharField(max_length=20, choices=Phase, default=Phase.QUARANTINED)
    rebuild_job = models.OneToOneField(Job, on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, editable=False)
    replacement_manifest = models.JSONField(null=True, editable=False)
    retirement_receipt = models.JSONField(null=True, editable=False)
