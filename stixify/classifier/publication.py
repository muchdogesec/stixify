"""Shared serialization and baseline for reviewed topic publication."""

from django.contrib.postgres.aggregates import ArrayAgg
from django.db import connection
from django.db.models import Q

from .models import Cluster


def lock_topic_publication():
    """Serialize catalogue writes until the enclosing PostgreSQL transaction ends."""
    if not connection.in_atomic_block:
        raise RuntimeError("Topic publication requires a database transaction.")
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [1378223196, 1])


def topic_catalogue_snapshot(exclude_topic_id=None):
    """Capture current UUIDs, published text and exact member relationships."""
    topics = Cluster.objects.all()
    if exclude_topic_id is not None:
        topics = topics.exclude(pk=exclude_topic_id)
    rows = topics.annotate(
        member_ids=ArrayAgg("members__pk", filter=Q(members__isnull=False)),
    ).values_list("pk", "label", "description", "public_member_count", "member_ids")
    return {
        str(identifier): {
            "label": label, "description": description, "public_member_count": count,
            "members": sorted(map(str, members or ())),
        }
        for identifier, label, description, count, members in rows
    }
