import textwrap
import uuid

from django.conf import settings
from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import OuterRef, Q, Subquery
from django_filters.rest_framework import FilterSet, filters
from drf_spectacular.utils import extend_schema, extend_schema_field, extend_schema_view
from rest_framework import decorators, mixins, status, viewsets, serializers
from rest_framework.response import Response
from stixify.web.serializers import BaseJobSerializer

from stixify.classifier.models import Cluster, TopicContinuation, published_topics
from stixify.worker.topics import build_topic_clusters

from . import autoschema as api_schema
from . import models
from dogesec_commons.utils import Pagination, Ordering
from django_filters.rest_framework import DjangoFilterBackend


class TopicBaseSerializer(serializers.ModelSerializer):

    class Meta:
        model = Cluster
        exclude = ["members", "created_at", "public_member_count"]


class TopicSerializer(TopicBaseSerializer):
    files_count = serializers.IntegerField(read_only=True, required=False)


class TopicMembershipSerializer(TopicBaseSerializer):
    member_ids = serializers.ListField(child=serializers.UUIDField(), read_only=True)
    previous_topic_id = serializers.UUIDField(read_only=True, allow_null=True)


class TopicPostSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(source="pk")
    title = serializers.CharField(source="name")

    class Meta:
        model = models.File
        fields = ["id", "title", "identity_id"]


class TopicDetailSerializer(TopicSerializer):
    files = serializers.SerializerMethodField()

    @extend_schema_field(TopicPostSerializer(many=True))
    def get_files(self, obj):
        files = (
            models.File.objects.filter(
                embedding__in=obj.members.all(),
                tlp_level__in=(models.TLP_Levels.CLEAR, models.TLP_Levels.GREEN),
            )
            .distinct()
        )
        return TopicPostSerializer(files, many=True).data


class TopicBuildSerializer(serializers.Serializer):
    force = serializers.BooleanField(default=False, help_text="Force regeneration even when embeddings/clusters already exist.")


class SimilarFileSerializer(serializers.Serializer):
    score = serializers.FloatField()
    id = serializers.UUIDField()
    name = serializers.CharField()
    tlp_level = serializers.ChoiceField(choices=models.TLP_Levels.choices)
    owner = serializers.CharField()


@extend_schema_view(
    list=extend_schema(
        summary="Search Topics",
        description=textwrap.dedent(
            """
            Returns all topics (clusters) produced by the classifier. Use the `label`
            filter for a case-insensitive partial-match search on the topic label.
            """
        ),
        responses={
            200: TopicSerializer,
            400: api_schema.DEFAULT_400_ERROR,
        },
    ),
    retrieve=extend_schema(
        summary="Get a Topic",
        description=textwrap.dedent(
            """
            Returns a single topic by its UUID, including the list of files
            that belong to that topic.
            """
        ),
        responses={
            200: TopicDetailSerializer,
            404: api_schema.DEFAULT_404_ERROR,
        },
    ),
    build_clusters=extend_schema(
        summary="Build topic clusters",
        description=textwrap.dedent(
            """
            When a new file is added, the existing clusters remain fixed and the app predicts where a new point would land, instead of changing the clusters every time.

            This will create a background job that runs topic clustering from available embeddings.

            The following parameters are available to pass in the body;

            * `force` (boolean, default `false`), setting to `true` will force a regeneration of clusters across all indexed files. Note, file topic IDs will change. You should only run as `true` if you want to destroy everything that exists, else `false` will regenerate the clusters but persist old topics.
            """
        ),
        request=TopicBuildSerializer,
        responses={
            201: BaseJobSerializer,
            400: api_schema.DEFAULT_400_ERROR,
            409: api_schema.DEFAULT_400_ERROR,
        },
    ),
)
class TopicView(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    openapi_tags = ["Topics"]
    pagination_class = Pagination("topics")
    lookup_url_kwarg = "topic_id"
    filter_backends = [DjangoFilterBackend, Ordering]
    ordering_fields = ["label", "files_count"]
    ordering = "files_count_descending"


    class filterset_class(FilterSet):
        label = filters.CharFilter(
            field_name="label",
            lookup_expr="icontains",
            help_text="Case-insensitive partial match search on topic label.",
        )
        file_id = filters.UUIDFilter(
            method="filter_public_file",
            help_text="Filter topics that contain the specified publicly visible file.",
        )

        def filter_public_file(self, queryset, name, value):
            return queryset.filter(
                members__file__id=value,
                members__file__tlp_level__in=(models.TLP_Levels.CLEAR, models.TLP_Levels.GREEN),
            )

    def get_queryset(self):
        return published_topics()

    def get_serializer_class(self):
        if self.action == "retrieve":
            return TopicDetailSerializer
        return TopicSerializer


    @extend_schema(
        summary="List published topic memberships",
        description="Provide report IDs for hosted visibility checks before counting or ranking topics.",
        responses={200: TopicMembershipSerializer(many=True)},
    )
    @decorators.action(methods=["GET"], detail=False, url_path="memberships")
    def memberships(self, request, *args, **kwargs):
        topics = self.get_queryset().annotate(
            member_ids=ArrayAgg(
                "members__file",
                filter=Q(members__file__tlp_level__in=(models.TLP_Levels.CLEAR, models.TLP_Levels.GREEN)),
                distinct=True,
            ),
            previous_topic_id=Subquery(
                TopicContinuation.objects.filter(next_topic_id=OuterRef("pk")).values("previous_topic_id")
            ),
        ).order_by("pk")
        page = self.paginate_queryset(topics)
        serializer = TopicMembershipSerializer(page, many=True, context=self.get_serializer_context())
        response = self.get_paginated_response(serializer.data)
        response["Cache-Control"] = "private, no-store"
        return response


    @decorators.action(methods=["PATCH"], detail=False, url_path="build_clusters")
    def build_clusters(self, request, *args, **kwargs):
        from .serializers import JobSerializer

        if settings.REQUIRE_TOPIC_REVIEW_CHECKPOINT:
            return Response(
                {"detail": "Publish topics through the reviewed workflow."},
                status=status.HTTP_409_CONFLICT,
            )

        s = TopicBuildSerializer(data=request.data)
        s.is_valid(raise_exception=True)

        job = models.Job.objects.create(
            id=uuid.uuid4(),
            type=models.JobType.BUILD_CLUSTERS,
            state=models.JobState.PROCESSING,
        )
        t = build_topic_clusters.si(
            job.id,
            force=s.validated_data["force"],
        )
        t.apply_async()
        obj = models.Job.objects.get(id=job.id)
        return Response(JobSerializer(obj).data, status=status.HTTP_201_CREATED)
