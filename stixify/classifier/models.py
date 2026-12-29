import uuid

from django.db import models
from django.utils import timezone
from pgvector.django import VectorField


class DocumentEmbedding(models.Model):
    """Stores text and its embedding."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    text = models.TextField()
    embedding = VectorField(dimensions=512, null=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(default=timezone.now)

    def __str__(self):
        return f"Doc {self.pk} ({len(self.text)} chars)"
    
    def __bool__(self):
        return self.embedding is not None


class Cluster(models.Model):
    """Cluster produced by HDBSCAN with a short label."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    label = models.CharField(max_length=255, blank=True)
    description = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    public_member_count = models.PositiveIntegerField(null=True, editable=False)
    members = models.ManyToManyField(DocumentEmbedding, related_name="clusters")

    def __str__(self):
        return f"Cluster {self.pk}: {self.label or '<unlabeled>'}"


class TopicContinuation(models.Model):
    """An unambiguous public continuation recorded with a full publication."""

    previous_topic_id = models.UUIDField(primary_key=True, editable=False)
    next_topic_id = models.UUIDField(unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)


class ReviewedTopicMemberChange(models.Model):
    """Keep the exact applied approval and its guarded inverse auditable."""

    checkpoint = models.CharField(primary_key=True, max_length=64, editable=False)
    topic_id = models.UUIDField(editable=False)
    report_id = models.UUIDField(editable=False)
    embedding_id = models.UUIDField(editable=False)
    before_digest = models.CharField(max_length=64, editable=False)
    after_digest = models.CharField(max_length=64, editable=False)
    retained_evidence_digest = models.CharField(max_length=64, editable=False)
    applied_at = models.DateTimeField(auto_now_add=True)
    reverted_at = models.DateTimeField(null=True, editable=False)


def published_topics():
    from stixify.web.models import TLP_Levels

    return (
        Cluster.objects.annotate(
            files_count=models.Count(
                "members__file",
                filter=models.Q(members__file__tlp_level__in=(TLP_Levels.CLEAR, TLP_Levels.GREEN)),
                distinct=True,
            ),
        )
        .filter(public_member_count__gt=0, public_member_count=models.F("files_count"))
        .exclude(label="")
    )
