from functools import reduce
import io
import logging
import operator
import re
import textwrap
import uuid
from django import forms
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import (
    viewsets,
    parsers,
    mixins,
    decorators,
    status,
    exceptions,
    request,
    validators,
)
from django.http import FileResponse, HttpRequest, HttpResponseNotFound
from django.utils.text import slugify
from dogesec_commons.objects.helpers import OBJECT_TYPES
from django.db.models import F, Value, CharField, Func, Q, Exists, OuterRef

from stixify.classifier.models import Cluster, DocumentEmbedding
from stixify.worker import tasks
from .md_helper import MarkdownImageReplacer
from django.http.response import HttpResponse

from drf_spectacular.utils import OpenApiParameter
from drf_spectacular.types import OpenApiTypes
from stix2arango.services import ArangoDBService
from stix2.utils import format_datetime as stix2_format_datetime

import typing
from django.conf import settings

from dogesec_commons.objects.helpers import ArangoDBHelper

from stixify.web.autoschema import DEFAULT_400_ERROR, DEFAULT_404_ERROR
from stixify.web.withdrawals import lock_file_for_report_mutation, quarantined_file_ids, quarantined_report_ids

if typing.TYPE_CHECKING:
    from stixify import settings
from .models import (
    PAP_LEVEL_STIX_ID_MAPPING,
    TLP_LEVEL_STIX_ID_MAPPING,
    File,
    Job,
    JobType,
    PAP_Levels,
    TLP_Levels,
    JobState,
)
from .serializers import (
    AttackNavigatorDomainSerializer,
    AttackNavigatorSerializer,
    BaseJobSerializer,
    ExactFileMatchSerializer,
    FileSerializer,
    FilePatchSerializer,
    HealthCheckSerializer,
    ImageSerializer,
    JobSerializer,
    ReprocessFilesSerializer,
    ReprocessSingleFileSerializer,
)
from .topics import SimilarFileSerializer
from .utils import PDFRenderer, Response, MinMaxDateFilter
from dogesec_commons.utils import Pagination, Ordering
from django_filters.rest_framework import DjangoFilterBackend, FilterSet, Filter
import django_filters.rest_framework as filters
from django_filters import fields as django_filters_fields
from kombu.exceptions import OperationalError
from stixify.worker.tasks import QUEUE_UNAVAILABLE_ERROR, new_task
from drf_spectacular.utils import extend_schema, extend_schema_view

from drf_spectacular.views import SpectacularAPIView
from rest_framework.response import Response

ADMIRALTY_MARKING_MAPPING = {
    "SOURCE": {
        "A": "marking-definition--cf438540-077a-56c7-b68e-82fcc2bb0208",
        "B": "marking-definition--b3cd9dd0-9081-5cbe-84d0-ef5bc11b8b13",
        "C": "marking-definition--3545f856-c5f5-5d2f-a1ae-102e0b6028b2",
        "D": "marking-definition--223ecfcc-22ce-5ece-b91c-a05a53a91959",
        "E": "marking-definition--9eff5f66-33b9-5e54-9868-72179b28ae12",
        "F": "marking-definition--adebda39-90c9-5ac0-9107-c26d86a6c3d8",
    },
    "INFORMATION": {
        "1": "marking-definition--2462b621-0825-5879-917c-082e0394bcf4",
        "2": "marking-definition--9cf59b27-57f8-5250-98f4-16c462d5652c",
        "3": "marking-definition--4c76ec83-d905-5ada-b0bf-8ae2fb9e9f4d",
        "4": "marking-definition--c36a018d-bc8e-57a4-a39d-9e7e31d1bc17",
        "5": "marking-definition--0a48adab-e7d5-5354-8a41-abf199fe2628",
        "6": "marking-definition--2244db4b-ee29-5b8c-bed4-c7ac784c647a",
    },
}


class SchemaViewCached(SpectacularAPIView):
    _schema = None

    def _get_schema_response(self, request):
        version = (
            self.api_version or request.version or self._get_version_parameter(request)
        )
        if not self.__class__._schema:
            generator = self.generator_class(
                urlconf=self.urlconf, api_version=version, patterns=self.patterns
            )
            self.__class__._schema = generator.get_schema(
                request=request, public=self.serve_public
            )
        return Response(
            data=self.__class__._schema,
            headers={
                "Content-Disposition": f'inline; filename="{self._get_filename(request, version)}"'
            },
        )


incident_classification_types = [
    "other",
    "apt_group",
    "vulnerability",
    "data_leak",
    "malware",
    "ransomware",
    "infostealer",
    "threat_actor",
    "campaign",
    "exploit",
    "cyber_crime",
    "indicators_of_compromise",
    "ttps",
]
ATTACK_DOMAINS = ["ics", "mobile", "enterprise"]


# Create your views here.
def _input_size_band(size_bytes):
    mib = 1024 * 1024
    if size_bytes < mib:
        return "under-1-mib"
    if size_bytes <= 10 * mib:
        return "1-to-10-mib"
    return "over-10-mib"


@extend_schema_view(
    list=extend_schema(
        summary="Search and retrieve a list of uploaded Files",
        description=textwrap.dedent(
            """
            This endpoint allows you to search for Files you've uploaded. This endpoint is particularly useful if you want to download the original File uploaded or find the Report object created for the uploaded File so you can retrieve the objects created for it.
            """
        ),
        responses={200: FileSerializer, 400: DEFAULT_400_ERROR},
    ),
    retrieve=extend_schema(
        summary="Get a File by ID",
        description=textwrap.dedent(
            """
            This endpoint will return information for a specific File using its ID.
            """
        ),
        parameters=[
            OpenApiParameter(
                "file_id",
                location=OpenApiParameter.PATH,
                type=OpenApiTypes.UUID,
                description="The `id` of the File. This will be the same as the UUID part of the STIX report object create from the file. (e.g. `3fa85f64-5717-4562-b3fc-2c963f66afa6`).",
            ),
        ],
        responses={200: FileSerializer, 400: DEFAULT_400_ERROR, 404: DEFAULT_404_ERROR},
    ),
    partial_update=extend_schema(
        summary="Update editable File metadata",
        description=textwrap.dedent(
            """
            Update the editable metadata on a File. This endpoint only supports changing the File `name`, `labels`, and `sources`.
            """
        ),
        request=FilePatchSerializer,
        responses={200: FileSerializer, 400: DEFAULT_400_ERROR, 404: DEFAULT_404_ERROR},
    ),
    destroy=extend_schema(
        summary="Delete a File by ID",
        description=textwrap.dedent(
            """
            This endpoint will delete a File using its ID. It will also delete the markdown, images and original file stored for this File.

            IMPORTANT: this request WILL also delete any STIX objects created from this file.
            """
        ),
        responses={204: {}, 404: DEFAULT_404_ERROR},
    ),
    create=extend_schema(
        responses={201: JobSerializer, 400: DEFAULT_400_ERROR},
        summary="Upload a new File",
        description=textwrap.dedent(
            """
            Upload a file to be processed by Stixify. During processing a file is turned into markdown by [file2txt](https://github.com/muchdogesec/file2txt/), which is then passed to [txt2stix](https://github.com/muchdogesec/txt2stix/) to .

            Files cannot be modified once uploaded.

            If you need to reprocess a file, you must upload it again. If you have lost a copy of the original file that you want to re-process, you can re-download it using the `download_url` value in the GET Files response.

            The response will contain the Job information, including the Job `id`. This can be used with the GET Jobs by ID endpoint to monitor the status of the Job.
            """
        ),
    ),
    reprocess=extend_schema(
        operation_id="v1_files_reprocess_single",
        summary="Reprocess an uploaded File",
        description=textwrap.dedent(
            """
            Reprocess a previously uploaded File with updated processing options.

            If you send `profile_id`, Stixify will use that Profile for reprocessing instead of the original one. This is useful when you want to rerun extraction with different Profile settings.

            If you send `skip_extraction`, Stixify will reuse existing extractions and rerun the remaining steps. This is useful when you want to avoid calling AI extraction endpoints again.

            `profile_id` and `skip_extraction` are mutually exclusive.
            """
        ),
        responses={
            201: JobSerializer,
            404: DEFAULT_404_ERROR,
            400: DEFAULT_400_ERROR,
        },
        request=ReprocessSingleFileSerializer,
    ),
    reprocess_files=extend_schema(
        operation_id="v1_files_reprocess_multiple",
        summary="Reprocess uploaded Files",
        description=textwrap.dedent(
            """
            Reprocess multiple Files selected by `file_ids`, `identity_id`, or both.

            `added_after` and `added_before` can be used to restrict the resolved Files
            by their immutable `added` timestamp. The response is one detached Job whose
            `extra.file_ids` contains the complete resolved set of Files.
            """
        ),
        responses={
            201: JobSerializer,
            400: DEFAULT_400_ERROR,
        },
        request=ReprocessFilesSerializer,
    ),
)
class FileView(
    mixins.CreateModelMixin,
    mixins.DestroyModelMixin,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    pagination_class = Pagination("files")
    serializer_class = FileSerializer
    parser_classes = [parsers.MultiPartParser]
    openapi_tags = ["Files"]
    lookup_url_kwarg = "file_id"
    openapi_path_params = [
        OpenApiParameter(
            lookup_url_kwarg,
            location=OpenApiParameter.PATH,
            type=OpenApiTypes.UUID,
            description="The `id` of the File (e.g. `3fa85f64-5717-4562-b3fc-2c963f66afa6`).",
        )
    ]
    ordering_fields = ["name", "created"]
    ordering = "created_descending"
    filter_backends = [DjangoFilterBackend, Ordering, MinMaxDateFilter]
    minmax_date_fields = ["created"]

    def get_queryset(self):
        return File.objects.exclude(pk__in=quarantined_file_ids())

    class filterset_class(FilterSet):
        id = filters.BaseCSVFilter(
            help_text="Filter the results by the id of the file (e.g. `3fa85f64-5717-4562-b3fc-2c963f66afa6`).",
            lookup_expr="in",
        )
        name = Filter(
            lookup_expr="icontains",
            help_text="Filter results by the `name` value assigned when uploading the File. Search is a wildcard so `threat` will match any name that contains the string `threat`.",
        )
        mode = filters.BaseInFilter(
            help_text="Filter results by the `mode` value assigned when uploading the File"
        )
        profile_id = filters.Filter(
            help_text="Filter by the `id` of the Profile to only include files processed by entered Profile ID. e.g. `7ac37275-9137-4648-80ad-a9aa200b73f0`"
        )
        job_state = filters.ChoiceFilter(
            field_name="job__state",
            help_text="Job state of the file",
            choices=JobState.choices,
        )

        admiralty_source_reliability = filters.ChoiceFilter(
            choices=File._meta.get_field("admiralty_source_reliability").choices,
            help_text="Filter Files by the Admiralty source reliability rating assigned to them (e.g. `A`).",
        )
        admiralty_information_credibility = filters.ChoiceFilter(
            choices=File._meta.get_field("admiralty_information_credibility").choices,
            help_text="Filter Files by the Admiralty information credibility rating assigned to them (e.g. `1`).",
        )
        pap_level = filters.ChoiceFilter(
            choices=PAP_Levels.choices,
            help_text="Filter Files by the PAP (Permissible Actions Protocol) marking assigned to them (e.g. `clear`).",
        )
        language = filters.CharFilter(
            field_name="txt2stix_data__language",
            lookup_expr="iexact",
            help_text="Filter Files by the ISO 639-1 language code detected for the File content (found at `txt2stix_data.language`). e.g. `en`.",
        )

        ai_describes_incident = filters.BooleanFilter(
            help_text="If `ai_content_check_provider` set in profile used to process report, AI will answer if file describes security incident. Default will show all reports, can filter those that only describe incident by setting to true."
        )
        ai_incident_classification = filters.MultipleChoiceFilter(
            choices=[(c, c) for c in incident_classification_types],
            help_text="If `ai_content_check_provider` set in profile used to process report, AI will attempt to classify security incident type (if file describes incident). Use this to filter by type AI reports.",
            method="ai_incident_classification_filter",
        )

        text = filters.CharFilter(
            method="semantic_search",
            help_text="Search the file `name` and `summary`. Similar to the `name` filter, but allows you to run in one query to include description.",
        )
        topic_id = filters.UUIDFilter(
            field_name="embedding__clusters",
            help_text="Filter files by topic ID. This is the `id` of the Cluster object linked to the file's embedding. You can find this ID in the `topics` list returned in the GET Topics endpoint.",
        )

        def semantic_search(self, queryset, name, text):
            from django.contrib.postgres.search import SearchQuery, SearchVector

            queryset = queryset.annotate(
                text=SearchVector("name", "summary", "ai_incident_summary"),
            )
            return queryset.filter(text=SearchQuery(text, search_type="websearch"))

        def ai_incident_classification_filter(self, queryset, name, value):
            filter = reduce(
                operator.or_,
                [Q(ai_incident_classification__icontains=s) for s in value],
            )
            return queryset.filter(filter)

    def perform_create(self, serializer):
        return super().perform_create(serializer)

    @extend_schema(responses={201: JobSerializer, 503: OpenApiTypes.OBJECT}, request=FileSerializer)
    def create(self, request, *args, **kwargs):
        serializer = FileSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        temp_file = request.FILES["file"]
        file_instance = serializer.save(mimetype=temp_file.content_type)
        job_instance = Job.objects.create(
            file=file_instance,
            extra={"input_size_band": _input_size_band(temp_file.size)},
        )
        job_serializer = JobSerializer(job_instance, context={"request": request})
        try:
            new_task(job_instance)
        except OperationalError:
            return Response(
                {"message": QUEUE_UNAVAILABLE_ERROR, "code": "job_queue_unavailable"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(job_serializer.data, status=status.HTTP_201_CREATED)

    @transaction.atomic
    def partial_update(self, request, *args, **kwargs):
        file_obj = lock_file_for_report_mutation(self.get_object().pk)
        serializer = FilePatchSerializer(
            instance=file_obj,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        ReportView.update_report(file_obj.report_id, serializer.validated_data, file_obj.modified)
        return Response(FileSerializer(file_obj, context={"request": request}).data)

    @transaction.atomic
    def perform_destroy(self, instance):
        super().perform_destroy(lock_file_for_report_mutation(instance.pk))

    @extend_schema(
        summary="Get the extractions performed on this File",
        description=textwrap.dedent(
            """
            When extractions are performed, txt2stix creates an extraction file to show the values extracted, what extractor was used, how relationships between extractions were made (if AI relationship mode used), the AI summary produced (if AI summary enabled), and details about the Attack Flow order detected (if enabled).

            Use this endpoint to view this file which can be useful to understanding how the output for the post was produced.
            """
        ),
        responses={200: dict},
    )
    @decorators.action(detail=True, methods=["GET"])
    def extractions(self, request, file_id=None, **kwargs):
        obj = self.get_object()
        return Response(obj.txt2stix_data or {})

    def get_parsers(self):
        if not hasattr(self, "action"):
            return [parsers.JSONParser(), parsers.MultiPartParser()]
        if self.action == "create":
            return [parsers.MultiPartParser()]
        return [parsers.JSONParser()]

    @extend_schema(
        responses={
            (200, "text/markdown"): OpenApiTypes.STR,
            (404, "application/json"): DEFAULT_404_ERROR,
        },
        summary="Get the processed markdown for a File",
        description=textwrap.dedent(
            """
            When a file is uploaded it is converted to markdown using [file2txt](https://github.com/muchdogesec/file2txt/) which is subsequently used to make extractions from. This endpoint will return that output.
            
            This endpoint is useful for debugging issues in extractions when you think there could be an issue with the content being passed to the extractors.
            """
        ),
        parameters=[
            OpenApiParameter(
                name="Location",
                type=OpenApiTypes.URI,
                location=OpenApiParameter.HEADER,
                description="redirect location of markdown file",
                response=[301],
            )
        ],
    )
    @decorators.action(detail=True, methods=["GET"])
    def markdown(self, request, *args, file_id=None, **kwargs):
        obj: File = self.get_object()
        if hasattr(obj, "reportwithdrawal"):
            raise exceptions.NotFound()
        if not obj.markdown_file:
            raise exceptions.NotFound({"error": "No markdown for this file"})

        images = {
            img.name: img.read_url()
            for img in obj.images.all()
        }
        resp_text = MarkdownImageReplacer.get_markdown(
            request.build_absolute_uri(),
            obj.markdown_file.read().decode(),
            images,
        )
        return FileResponse(
            streaming_content=resp_text,
            content_type="text/markdown",
            filename="markdown.md",
        )

    @extend_schema(
        responses={
            (200, "application/pdf"): OpenApiTypes.BINARY,
            (404, "application/json"): DEFAULT_404_ERROR,
        },
        summary="Get the archived PDF copy of the File",
        description=textwrap.dedent(
            """
            Whan a file is uploaded, it is converted to pdf and saved.
            
            This endpoint is useful for loading the file in a generic pdf viewer (vs. trying to work with different filetypes of the original input).
            """
        ),
    )
    @decorators.action(detail=True, methods=["GET"], renderer_classes=[PDFRenderer])
    def pdf(self, request, *args, file_id=None, **kwargs):
        obj: File = self.get_object()
        if hasattr(obj, "reportwithdrawal"):
            raise exceptions.NotFound()
        if not obj.archived_pdf:
            raise exceptions.NotFound({"error": "No archived PDF for this file"})
        _, _, name = obj.archived_pdf.name.rpartition("/")
        response = HttpResponse(obj.archived_pdf.open(), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{name}"'
        return response

    @extend_schema(
        responses={
            200: ImageSerializer(many=True),
            404: DEFAULT_404_ERROR,
            400: DEFAULT_400_ERROR,
        },
        filters=False,
        summary="Retrieve images found in a File",
        description=textwrap.dedent(
            """
            When [file2txt](https://github.com/muchdogesec/file2txt/) processes a file it will extract all images from the file and store them locally. You can see these images referenced in the markdown produced (see File markdown endpoint). This endpoint lists the image files found in the File selected.
            """
        ),
    )
    @decorators.action(detail=True, pagination_class=Pagination("images"))
    def images(self, request, file_id=None, image=None):
        file = self.get_object()
        if hasattr(file, "reportwithdrawal"):
            raise exceptions.NotFound()
        queryset = file.images.order_by("name")
        paginator = Pagination("images")

        page = paginator.paginate_queryset(queryset, request, self)

        if page is not None:
            serializer = ImageSerializer(page, many=True, context=dict(request=request))
            return paginator.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    @extend_schema(
        responses={200: {}, 404: DEFAULT_404_ERROR},
        summary="Get summary of the file content",
        description=textwrap.dedent(
            """
            If `ai_content_check_provider` was enabled, this endpoint will return a summary of the report. This is useful to get a quick understanding of the contents of the report.

            The prompt used to generate the summary can be seen in [txt2stix here](https://github.com/muchdogesec/txt2stix/blob/main/txt2stix/ai_extractor/prompts.py).

            If you want a summary but `ai_content_check_provider` was not enabled during processing, you will need to process the file again.
            """
        ),
    )
    @decorators.action(methods=["GET"], detail=True)
    def summary(self, request, file_id=None):
        obj = self.get_object()
        if not obj.summary:
            raise exceptions.NotFound({"error": "No summary for this file"})
        return FileResponse(
            streaming_content=io.BytesIO(obj.summary.encode()),
            content_type="text/markdown",
            filename="summary.md",
        )
    
    @extend_schema(
        summary="Get exact original-file matches",
        description=(
            "Returns up to 20 completed imports from other identities with the same "
            "original bytes. Both files must be TLP:CLEAR or TLP:GREEN."
        ),
        responses={200: ExactFileMatchSerializer(many=True), 404: DEFAULT_404_ERROR},
        filters=False,
    )
    @decorators.action(methods=["GET"], detail=True, pagination_class=None)
    def exact_matches(self, request, file_id=None):
        report = self.get_object()
        public_levels = (TLP_Levels.CLEAR, TLP_Levels.GREEN)
        if not report.original_sha256 or report.tlp_level not in public_levels:
            return Response([])

        completed_imports = Job.objects.filter(type=JobType.IMPORT_FILE, state=JobState.COMPLETED)
        if not completed_imports.filter(file_id=report.pk).exists():
            return Response([])

        matches = (
            File.objects.filter(original_sha256=report.original_sha256, tlp_level__in=public_levels)
            .exclude(identity_id=report.identity_id)
            .filter(Exists(completed_imports.filter(file_id=OuterRef("pk"))))
            .only("id")
            .order_by("-created", "pk")[:20]
        )
        return Response(ExactFileMatchSerializer(matches, many=True).data)

    @extend_schema(
        summary="Get similar files",
        description=textwrap.dedent(
            """
            Returns up to 5 files with the most similar embedding to the selected file.

            You can optionally pass `visible_to` to only return files visible to the given
            identity. A file is considered visible when it is owned by that identity or its
            `tlp_level` is `clear` or `green`.
            """
        ),
        parameters=[
            OpenApiParameter(
                "visible_to",
                description="Only include similar files visible to this identity (e.g `identity--2b9581df-ef82-4001-95d4-1359c22e34c0`).",
                type=OpenApiTypes.STR,
            )
        ],
        responses={200: SimilarFileSerializer(many=True), 404: DEFAULT_404_ERROR},
        filters=False,
    )
    @decorators.action(methods=["GET"], detail=True, pagination_class=None)
    def similar_files(self, request, file_id=None):
        obj = self.get_object()
        if not obj.embedding:
            raise exceptions.NotFound({"error": "No embedding for this file"})
        visible_to = set(filter(None, request.query_params.get("visible_to", "").split(",")))
        similar_files = obj.similar_posts(visible_to=visible_to)
        return Response(SimilarFileSerializer(similar_files, many=True).data)
    
    @decorators.action(methods=["PATCH"], detail=True)
    def reprocess(self, request, file_id=None, **kwargs):
        with transaction.atomic():
            file_obj = lock_file_for_report_mutation(self.get_object().pk)
            s = ReprocessSingleFileSerializer(data=request.data)
            s.is_valid(raise_exception=True)
            if s.validated_data["skip_extraction"] and not file_obj.txt2stix_data:
                raise exceptions.ValidationError(
                    {"error": "Cannot skip extraction on unprocessed file"}
                )
            job = tasks.create_reprocessing_job(
                [file_obj.id], self._reprocess_options(s.validated_data), dispatch=False,
            )
        tasks.new_task(job)
        return Response(
            JobSerializer(job, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    @staticmethod
    def _reprocess_options(validated_data):
        options = {}
        for key in (
            "identity_id",
            "profile_id",
            "skip_extraction",
            "added_after",
            "added_before",
        ):
            if key not in validated_data:
                continue
            value = validated_data[key]
            if hasattr(value, "isoformat"):
                value = value.isoformat()
            elif value is not None and not isinstance(value, bool):
                value = str(value)
            options[key] = value
        return options

    @decorators.action(
        methods=["PATCH"], detail=False, url_path="reprocess"
    )
    def reprocess_files(self, request, **kwargs):
        serializer = ReprocessFilesSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        requested_ids = [str(file_id) for file_id in data.get("file_ids", [])]
        existing_ids = {
            str(file_id)
            for file_id in self.get_queryset().filter(pk__in=requested_ids).values_list(
                "pk", flat=True
            )
        }
        missing_ids = [
            file_id for file_id in requested_ids if file_id not in existing_ids
        ]
        if missing_ids:
            raise exceptions.ValidationError(
                {"file_ids": [f"Unknown File IDs: {', '.join(missing_ids)}"]}
            )

        files = self.get_queryset()
        if data.get("added_after"):
            files = files.filter(added__gte=data["added_after"])
        if data.get("added_before"):
            files = files.filter(added__lte=data["added_before"])

        eligible_explicit_ids = {
            str(file_id)
            for file_id in files.filter(pk__in=requested_ids).values_list("pk", flat=True)
        }
        resolved_ids = []
        seen = set()
        for file_id in requested_ids:
            if file_id in eligible_explicit_ids and file_id not in seen:
                resolved_ids.append(file_id)
                seen.add(file_id)

        if identity_id := data.get("identity_id"):
            identity_file_ids = files.filter(identity_id=identity_id).order_by(
                "added", "id"
            ).values_list("pk", flat=True)
            for file_id in identity_file_ids:
                file_id = str(file_id)
                if file_id not in seen:
                    resolved_ids.append(file_id)
                    seen.add(file_id)

        if not resolved_ids:
            raise exceptions.ValidationError(
                {"file_ids": ["No Files matched the supplied selectors"]}
            )

        if data["skip_extraction"]:
            unprocessed_ids = [
                str(file_id)
                for file_id, extraction_data in File.objects.filter(
                    pk__in=resolved_ids
                ).values_list("pk", "txt2stix_data")
                if not extraction_data
            ]
            if unprocessed_ids:
                raise exceptions.ValidationError(
                    {
                        "file_ids": [
                            "Cannot skip extraction for unprocessed Files: "
                            + ", ".join(unprocessed_ids)
                        ]
                    }
                )

        job = tasks.create_reprocessing_job(
            resolved_ids, self._reprocess_options(data)
        )
        return Response(
            JobSerializer(job, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


@extend_schema_view(
    list=extend_schema(
        summary="Search and retrieve a list of Jobs",
        description=textwrap.dedent(
            """
            Jobs track the status of File upload, conversion of the File into markdown and the extraction of the data from the text. For every new File added a job will be created. The `id` of a Job is printed in the POST responses, but you can use this endpoint to search for the `id` again, if required.
            """
        ),
        responses={200: JobSerializer, 400: DEFAULT_400_ERROR},
    ),
    retrieve=extend_schema(
        summary="Get a job by ID",
        description=textwrap.dedent(
            """
            Using a Job ID you can retrieve information about its state via this endpoint. This is useful to see if a Job is still processing, if an error has occurred (and at what stage), or if it has completed.
            """
        ),
        parameters=[
            OpenApiParameter(
                "job_id",
                location=OpenApiParameter.PATH,
                type=OpenApiTypes.UUID,
                description="The `id` of the Job.",
            ),
        ],
        responses={200: JobSerializer, 404: DEFAULT_404_ERROR},
    ),
)
class JobView(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    viewsets.GenericViewSet,
):
    openapi_tags = ["Jobs"]
    pagination_class = Pagination("jobs")
    serializer_class = JobSerializer
    lookup_url_kwarg = "job_id"

    ordering_fields = ["state", "run_datetime", "completion_time"]
    ordering = "run_datetime_descending"
    filter_backends = [DjangoFilterBackend, Ordering]

    def get_queryset(self):
        return Job.objects.all()

    class filterset_class(FilterSet):
        file_id = filters.UUIDFilter(
            method="filter_file_id", label="Filter Jobs by File `id`"
        )
        state = filters.BaseCSVFilter(
            help_text="Filter Jobs by their state.", lookup_expr="in"
        )

        def filter_file_id(self, queryset, name, value):
            return queryset.filter(
                Q(file_id=value) | Q(extra__file_ids__contains=[str(value)])
            )


@extend_schema_view(
    list=extend_schema(
        summary="Search for Report objects created from Files",
        description=textwrap.dedent(
            """
            When a file is uploaded a STIX report object will be created for it. The file `id` will match the UUID part of the STIX report object (e.g. `report--UUID`).
            """
        ),
    ),
    retrieve=extend_schema(
        summary="Get a Report object using its ID",
        description=textwrap.dedent(
            """
            Get a Report object using its ID
            """
        ),
    ),
    objects=extend_schema(
        summary="Get all objects linked to a Report ID",
        description=textwrap.dedent(
            """
            This endpoint returns all STIX objects that were extracted from the uploaded File linked to this report.
            """
        ),
    ),
    list_attack_navigators=extend_schema(
        summary="Show available ATT&CK Navigator Domains",
        description=textwrap.dedent(
            """
            This endpoint will return available ATT&CK Navigator layers for this post.

            An ATT&CK Navigator layer will only be generated if `ai_create_attack_navigator_layer` is set to true, and you enable ATT&CK Enterprise/ICS/Mobile extractions (which extract data).
            """
        ),
        responses={200: AttackNavigatorSerializer},
    ),
    retrieve_attack_navigators=extend_schema(
        summary="Retrieve the ATT&CK Navigator layer",
        description=textwrap.dedent(
            """
            This endpoint will return the ATT&CK Navigator layer for the specified domain. The layer file produced can be imported directly to the ATT&CK Navigator.

            Note, if no ATT&CK Navigator layer exists for the specified domain, for the post, a 404 will be returned. You can check if a layer exists using the show available layers endpoint.
            """
        ),
        parameters=[
            OpenApiParameter(
                "attack_domain", enum=ATTACK_DOMAINS, location=OpenApiParameter.PATH
            )
        ],
        responses={200: AttackNavigatorDomainSerializer},
    ),
)
class ReportView(viewsets.ViewSet):
    openapi_tags = ["Reports"]
    skip_list_view = True
    lookup_url_kwarg = "report_id"
    lookup_value_regex = (
        r"report--[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    )
    openapi_path_params = [
        OpenApiParameter(
            lookup_url_kwarg,
            location=OpenApiParameter.PATH,
            type=dict(
                pattern=r"^report--[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
            ),
            description="The `id` of the Report. e.g. `report--3fa85f64-5717-4562-b3fc-2c963f66afa6`.",
        )
    ]

    SORT_PROPERTIES = [
        "created_descending",
        "created_ascending",
        "name_descending",
        "name_ascending",
        "confidence_descending",
        "confidence_ascending",
    ]

    @extend_schema()
    def retrieve(self, request, *args, **kwargs):
        report_id = kwargs.get(self.lookup_url_kwarg)
        report_id = self.validate_report_id(report_id)
        return self.get_report(report_id, request)

    @classmethod
    def get_report(cls, report_id, request=None):
        report_id = cls.fix_report_id(report_id)
        if report_id in quarantined_report_ids():
            raise exceptions.NotFound()
        return ArangoDBHelper(settings.VIEW_NAME, request).get_objects_by_id(report_id)

    @extend_schema(
        responses=ArangoDBHelper.get_paginated_response_schema(),
        parameters=ArangoDBHelper.get_schema_operation_parameters()
        + [
            OpenApiParameter(
                "identity",
                description="Filter the result by only the reports created by this identity. Pass in the format `identity--b1ae1a15-6f4b-431e-b990-1b9678f35e15`",
            ),
            OpenApiParameter(
                "visible_to",
                description="Only show reports that are visible to the Identity `id` passed. e.g. passing `identity--b1ae1a15-6f4b-431e-b990-1b9678f35e15` would only show reports created by that identity (with any TLP level) or reports created by another identity ID but only if they are marked with `TLP:CLEAR` or `TLP:GREEN`.",
            ),
            OpenApiParameter(
                "name",
                description="Filter by the `name` of a report. Search is wildcard so `exploit` will match `exploited`, `exploits`, etc.",
            ),
            OpenApiParameter(
                "tlp_level",
                description="Filter the results by TLP marking of the Report object (set at file upload time).",
                enum=[f[0] for f in TLP_Levels.choices],
            ),
            OpenApiParameter(
                "admiralty_source_reliability",
                description="Filter the results by the Admiralty source reliability marking applied to the Report object (set at file upload time). Checks the `object_marking_refs` of the Report object for the marking definition `id` matching the rating selected.",
                enum=[f[0] for f in File._meta.get_field("admiralty_source_reliability").choices],
            ),
            OpenApiParameter(
                "admiralty_information_credibility",
                description="Filter the results by the Admiralty information credibility marking applied to the Report object (set at file upload time). Checks the `object_marking_refs` of the Report object for the marking definition `id` matching the rating selected.",
                enum=[f[0] for f in File._meta.get_field("admiralty_information_credibility").choices],
            ),
            OpenApiParameter(
                "pap_level",
                description="Filter the results by PAP (Permissible Actions Protocol) marking of the Report object (set at file upload time). Checks the `object_marking_refs` of the Report object for the marking definition `id` matching the level selected.",
                enum=[f[0] for f in PAP_Levels.choices],
            ),
            OpenApiParameter(
                "lang",
                description="Filter the results by the `lang` property of the Report object. This is the ISO 639-1 language code detected for the report content (e.g. `en`).",
            ),
            OpenApiParameter(
                "description",
                description="Filter by the content in a report `description` (which contains the markdown version of the report). Will search for descriptions that contain the value entered. Search is wildcard so `exploit` will match `exploited`, `exploits`, etc.",
            ),
            OpenApiParameter(
                "labels",
                description="Searches the `labels` property of Report objects for the value entered. Search is wildcard so `exploit` will match `exploited`, `exploits`, etc.",
            ),
            OpenApiParameter(
                "ai_incident_classification",
                style="form",
                explode=False,
                many=True,
                description="If `ai_content_check_provider` set in profile used to process report, AI will attempt to classify security incident type (if file describes incident). Use this to filter by type AI reports.",
                enum=incident_classification_types,
            ),
            OpenApiParameter(
                "confidence_min",
                description="The minimum confidence score of a report `0` is no confidence, `1` is lowest, `100` is highest.",
                type=OpenApiTypes.NUMBER,
            ),
            OpenApiParameter(
                "created_max",
                description="Maximum value of `created` value to filter by in format `YYYY-MM-DD`.",
            ),
            OpenApiParameter(
                "created_min",
                description="Minimum value of `created` value to filter by in format `YYYY-MM-DD`.",
            ),
            OpenApiParameter(
                "sort",
                description="Sort the results by selected property",
                enum=SORT_PROPERTIES,
            ),
            OpenApiParameter(
                "topic_id",
                description="Filter reports by topic ID. This is the `id` of the Cluster object linked to the file's embedding. You can find this ID in the `topics` list returned in the GET Topics endpoint.",
                type=OpenApiTypes.UUID,
            )
        ],
    )
    def list(self, request, *args, **kwargs):
        return self.get_reports()

    @extend_schema(
        responses=ArangoDBHelper.get_paginated_response_schema(),
        parameters=ArangoDBHelper.get_schema_operation_parameters()
        + [
            OpenApiParameter(
                "visible_to",
                description="Only show reports that are visible to the Identity `id` passed. e.g. passing `identity--b1ae1a15-6f4b-431e-b990-1b9678f35e15` would only show reports created by that identity (with any TLP level) or reports created by another identity ID but only if they are marked with `TLP:CLEAR` or `TLP:GREEN`.",
            ),
            OpenApiParameter(
                "types",
                many=True,
                explode=False,
                description="Filter the results by one or more STIX Object types",
                enum=OBJECT_TYPES,
            ),
            OpenApiParameter(
                "ignore_embedded_sro",
                type=bool,
                description="If set to `true` all embedded SROs are removed from the response.",
            ),
        ],
    )
    @decorators.action(methods=["GET"], detail=True)
    def objects(self, request, *args, report_id=..., **kwargs):
        report_id = self.validate_report_id(report_id)
        return self.get_report_objects(self.fix_report_id(report_id))

    @classmethod
    def fix_report_id(self, report_id):
        if report_id.startswith("report--"):
            return report_id
        return "report--" + report_id

    @classmethod
    def validate_report_id(self, report_id: str):
        if not report_id.startswith("report--"):
            raise validators.ValidationError(
                {
                    self.lookup_url_kwarg: f"`{report_id}`: must be a valid STIX report id"
                }
            )
        report_uuid = report_id.replace("report--", "")
        try:
            uuid.UUID(report_uuid)
        except Exception as e:
            raise validators.ValidationError(
                {self.lookup_url_kwarg: f"`{report_id}`: {e}"}
            )
        return report_uuid

    @classmethod
    def update_report(cls, report_id, validated_data, modified=None):
        report = cls.get_report(report_id).data
        for k in ["name", "labels"]:
            if k not in validated_data:
                continue
            report[k] = validated_data[k]
        if 'sources' in validated_data:
            report["external_references"] = [x for x in report.get('external_references', []) if x["source_name"] != "stixify_source"]
            for source in validated_data['sources']:
                report["external_references"].append(
                    dict(
                        source_name="stixify_source",
                        url=source,
                    )
                )
        report["modified"] = stix2_format_datetime(modified or timezone.now())
        helper = ArangoDBHelper(settings.VIEW_NAME, None)
        returned = helper.execute_query(
            """
            FOR doc IN @@collection_vertex
            FILTER doc.id == @new_report.id
            UPDATE doc WITH @new_report IN @@collection_vertex OPTIONS { waitForSync: true }
            RETURN NULL
            """,
            bind_vars={
                "@collection_vertex": settings.ARANGODB_COLLECTION + "_vertex_collection",
                "new_report": report,
            },
            paginate=False,
        )
        return returned == [None]

    @classmethod
    def withdrawal_graph_exists(cls, report_id):
        helper = ArangoDBHelper(settings.VIEW_NAME, request.Request(HttpRequest()))
        report_id = cls.fix_report_id(report_id)
        for suffix in ("edge", "vertex"):
            collection = f"{settings.ARANGODB_COLLECTION}_{suffix}_collection"
            if helper.db.has_collection(collection) and list(helper.db.aql.execute(
                "FOR doc IN @@collection FILTER doc._stixify_report_id == @report_id "
                "LIMIT 1 RETURN doc._key",
                bind_vars={"@collection": collection, "report_id": report_id},
            )):
                return True
        return bool(list(helper.db.aql.execute(
            "FOR doc IN @@view SEARCH doc._stixify_report_id == @report_id "
            "OPTIONS {waitForSync: true} LIMIT 1 RETURN doc._key",
            bind_vars={"@view": settings.VIEW_NAME, "report_id": report_id},
        )))

    @classmethod
    def withdrawal_graph_is_red(cls, report_id, identity_id):
        return cls._read_withdrawal_red_graph(report_id, identity_id, snapshot=False) is not None

    @classmethod
    def withdrawal_red_report_snapshot(cls, report_id, identity_id):
        return cls._read_withdrawal_red_graph(report_id, identity_id, snapshot=True)

    @classmethod
    def _read_withdrawal_red_graph(cls, report_id, identity_id, *, snapshot):
        helper = ArangoDBHelper(settings.VIEW_NAME, request.Request(HttpRequest()))
        marks = TLP_LEVEL_STIX_ID_MAPPING
        rows = list(helper.db.aql.execute(
            """
            FOR doc IN @@view
            SEARCH doc._stixify_report_id == @report_id
            OPTIONS {waitForSync: true}
            FILTER (doc.id == @report_id AND doc.type == "report")
                OR @public_markings ANY IN (doc.object_marking_refs || [])
            RETURN @snapshot ? KEEP(doc, KEYS(doc, true))
                : {id: doc.id, type: doc.type, created_by_ref: doc.created_by_ref,
                   object_marking_refs: doc.object_marking_refs}
            """,
            bind_vars={
                "@view": settings.VIEW_NAME, "report_id": cls.fix_report_id(report_id),
                "snapshot": snapshot, "public_markings": [marks[TLP_Levels.CLEAR], marks[TLP_Levels.GREEN]],
            },
        ))
        if len(rows) != 1:
            return None
        report = rows[0]
        markings = report.get("object_marking_refs")
        if (
            report.get("id") != cls.fix_report_id(report_id)
            or report.get("type") != "report"
            or report.get("created_by_ref") != identity_id
            or not isinstance(markings, list)
            or not all(isinstance(mark, str) for mark in markings)
            or marks[TLP_Levels.RED] not in markings
            or {marks[TLP_Levels.CLEAR], marks[TLP_Levels.GREEN]}.intersection(markings)
        ):
            return None
        return report

    @classmethod
    def remove_report(cls, report_id, *, imported=False):
        db_service = ArangoDBService(
            settings.ARANGODB_DATABASE,
            [],
            [],
            create=False,
            username=settings.ARANGODB_USERNAME,
            password=settings.ARANGODB_PASSWORD,
            host_url=settings.ARANGODB_HOST_URL,
        )
        helper = ArangoDBHelper(settings.VIEW_NAME, request.Request(HttpRequest()))
        report_id = cls.fix_report_id(report_id)
        if imported:
            # A worker can die just after writing the graph. The search view
            # may still be missing some or all of those vertices and edges.
            # Delete from the backing collections and use the actual STIX IDs
            # to restore the latest surviving versions of shared objects.
            edge = settings.ARANGODB_COLLECTION + "_edge_collection"
            vertex = settings.ARANGODB_COLLECTION + "_vertex_collection"
            graph_changed = False
            for collection in (edge, vertex):
                if not helper.db.has_collection(collection):
                    continue
                removed = helper.execute_query(
                    """
                    FOR doc IN @@collection
                    FILTER doc._stixify_report_id == @report_id
                    REMOVE doc IN @@collection
                    RETURN OLD.id
                    """,
                    bind_vars={"@collection": collection, "report_id": report_id},
                    paginate=False,
                )
                if removed:
                    graph_changed = True
                    db_service.update_is_latest_several_chunked(removed, collection, edge)
            if graph_changed:
                # Reads use ArangoSearch. Do not acknowledge deletion while
                # the view can still return a private copy from its old snapshot.
                from arango.exceptions import AQLQueryExecuteError

                try:
                    helper.db.aql.execute(
                        "FOR doc IN @@view SEARCH doc._stixify_report_id == @report_id "
                        "OPTIONS {waitForSync: true} LIMIT 1 RETURN doc._key",
                        bind_vars={"@view": settings.VIEW_NAME, "report_id": report_id},
                    )
                except AQLQueryExecuteError as exc:
                    # A missing view has no stale results to synchronize.
                    if exc.error_code != 1203:
                        raise
            return
        bind_vars = {
            "@collection": helper.collection,
            "report_id": report_id,
        }
        query = """
            FOR doc in @@collection
            FILTER doc._stixify_report_id == @report_id
            RETURN doc._id
        """
        collections: dict[str, list] = {}
        out = helper.execute_query(query, bind_vars=bind_vars, paginate=False)
        for key in out:
            collection, key = key.split("/", 2)
            collections[collection] = collections.get(collection, [])
            collections[collection].append(dict(_key=key))

        for collection, objects in collections.items():
            helper.db.collection(collection).delete_many(objects, silent=True)
            db_service.update_is_latest_several_chunked(
                [object_key["_key"].split("+")[0] for object_key in objects],
                collection,
                collection.removesuffix("_vertex_collection").removesuffix(
                    "_edge_collection"
                )
                + "_edge_collection",
            )

    def get_reports(self, id=None):
        helper = ArangoDBHelper(settings.VIEW_NAME, self.request)
        filters = ["FILTER doc.id NOT IN @quarantined_reports"]
        bind_vars = {
            "@collection": helper.collection,
            "type": "report",
            "quarantined_reports": quarantined_report_ids(),
        }

        if q := helper.query_as_array("identity"):
            bind_vars["identities"] = q
            filters.append("FILTER doc.created_by_ref IN @identities")

        if topic_ids := helper.query_as_array("topic_id"):
            members = Cluster.objects.filter(id__in=topic_ids).values_list("members__id", flat=True)
            bind_vars["topic_id_matches"] = ["report--" + str(file_id) for file_id in members]
            filters.append("FILTER doc.id IN @topic_id_matches")

        if q := helper.query.get("visible_to"):
            bind_vars["visible_to"] = q
            bind_vars["marking_visible_to_all"] = (
                TLP_LEVEL_STIX_ID_MAPPING[TLP_Levels.GREEN],
                TLP_LEVEL_STIX_ID_MAPPING[TLP_Levels.CLEAR],
            )
            filters.append(
                "FILTER doc.created_by_ref == @visible_to OR @marking_visible_to_all ANY IN doc.object_marking_refs"
            )

        if tlp_level := helper.query.get("tlp_level"):
            bind_vars["tlp_level_stix_id"] = TLP_LEVEL_STIX_ID_MAPPING.get(tlp_level)
            filters.append("FILTER @tlp_level_stix_id IN doc.object_marking_refs")

        if rating := helper.query.get("admiralty_source_reliability"):
            bind_vars["admiralty_source_reliability_stix_id"] = ADMIRALTY_MARKING_MAPPING["SOURCE"].get(rating)
            filters.append("FILTER @admiralty_source_reliability_stix_id IN doc.object_marking_refs")

        if rating := helper.query.get("admiralty_information_credibility"):
            bind_vars["admiralty_information_credibility_stix_id"] = ADMIRALTY_MARKING_MAPPING["INFORMATION"].get(rating)
            filters.append("FILTER @admiralty_information_credibility_stix_id IN doc.object_marking_refs")

        if pap_level := helper.query.get("pap_level"):
            bind_vars["pap_level_stix_id"] = PAP_LEVEL_STIX_ID_MAPPING.get(pap_level)
            filters.append("FILTER @pap_level_stix_id IN doc.object_marking_refs")

        if q := helper.query.get("lang"):
            bind_vars["lang"] = q.lower()
            filters.append("FILTER LOWER(doc.lang) == @lang")

        if q := helper.query.get("name"):
            bind_vars["name"] = q.lower()
            filters.append("FILTER CONTAINS(LOWER(doc.name), @name)")

        if q := helper.query.get("description"):
            bind_vars["description"] = q.lower()
            filters.append("FILTER CONTAINS(LOWER(doc.description), @description)")

        if term := helper.query.get("labels"):
            bind_vars["labels"] = term.lower()
            filters.append(
                "FILTER doc.labels[? ANY FILTER CONTAINS(LOWER(CURRENT), @labels)]"
            )

        if term := helper.query.get("confidence_min"):
            if term.replace(".", "").isdigit():
                bind_vars["confidence_min"] = float(term)
                filters.append("FILTER doc.confidence >= @confidence_min")

        if term := helper.query.get("created_max"):
            bind_vars["created_max"] = term
            filters.append("FILTER doc.created <= @created_max")
        if term := helper.query.get("created_min"):
            bind_vars["created_min"] = term
            filters.append("FILTER doc.created >= @created_min")

        if classifications := helper.query_as_array("ai_incident_classification"):
            bind_vars["classifications"] = [
                "classification." + x.lower().replace(" ", "_") for x in classifications
            ]
            filters.append("FILTER @classifications ANY IN doc.labels")

        query = """
            FOR doc in @@collection
            FILTER doc.type == @type AND doc._is_latest
            // <other filters>
            #more_filters
            // </other filters>
            #sort_statement
            LIMIT @offset, @count
            RETURN KEEP(doc, KEYS(doc, true))
        """
        return helper.execute_query(
            query.replace("#more_filters", "\n".join(filters)).replace(
                "#sort_statement", helper.get_sort_stmt(self.SORT_PROPERTIES)
            ),
            bind_vars=bind_vars,
        )

    def get_report_objects(self, report_id):
        if self.fix_report_id(report_id) in quarantined_report_ids():
            raise exceptions.NotFound()
        helper = ArangoDBHelper(settings.VIEW_NAME, self.request)

        types = helper.query.get("types", "")
        filters = []
        bind_vars = {
            "@collection": settings.VIEW_NAME,
            "report_id": report_id,
            "types": (
                list(OBJECT_TYPES.intersection(types.split(","))) if types else None
            ),
        }
        visible_to_filter = ""
        if q := helper.query.get("visible_to"):
            bind_vars["visible_to"] = q
            bind_vars["marking_visible_to_all"] = (
                TLP_LEVEL_STIX_ID_MAPPING[TLP_Levels.GREEN],
                TLP_LEVEL_STIX_ID_MAPPING[TLP_Levels.CLEAR],
            )
            visible_to_filter = "FILTER doc.created_by_ref == @visible_to OR @marking_visible_to_all ANY IN doc.object_marking_refs"

        if q := helper.query_as_bool("ignore_embedded_sro", default=False):
            filters.append("FILTER doc._is_ref != TRUE")

        query = """
            LET report = FIRST(
                FOR doc in @@collection
                SEARCH doc.id == @report_id
                #visible_to
                RETURN doc.id
            )
            FOR doc in @@collection
            SEARCH report != NULL AND doc._stixify_report_id == @report_id
            FILTER NOT @types OR doc.type IN @types
            #more_filters
            LIMIT @offset, @count
            RETURN KEEP(doc, KEYS(doc, TRUE))
        """.replace(
            "#visible_to", visible_to_filter
        ).replace(
            "#more_filters", "\n".join(filters)
        )
        return helper.execute_query(query, bind_vars=bind_vars)

    @decorators.action(
        detail=True,
        methods=["GET"],
        url_path="attack-navigator",
    )
    def list_attack_navigators(self, request, report_id=None, **kwargs):
        if report_id in quarantined_report_ids():
            raise exceptions.NotFound()
        post_file: File = get_object_or_404(File, pk=report_id[8:])
        layers = (post_file.txt2stix_data or {}).get("navigator_layer") or []
        s = AttackNavigatorSerializer(
            data={layer["domain"].removesuffix("-attack"): True for layer in layers}
        )
        s.is_valid()
        return Response(s.data)

    @decorators.action(
        detail=True,
        methods=["GET"],
        url_path="attack-navigator/(?P<attack_domain>ics|mobile|enterprise)",
    )
    def retrieve_attack_navigators(
        self, request, report_id=None, attack_domain=None, **kwargs
    ):
        if report_id in quarantined_report_ids():
            raise exceptions.NotFound()
        post_file: File = get_object_or_404(File, pk=report_id[8:])
        if attack_domain not in ATTACK_DOMAINS:
            raise exceptions.NotFound({"error": "unknown attack domain"})
        layers = (post_file.txt2stix_data or {}).get("navigator_layer") or []
        layers = {layer["domain"].removesuffix("-attack"): layer for layer in layers}
        if not layers.get(attack_domain):
            raise exceptions.NotFound(
                {"error": "no navigator for this domain", "domains": list(layers)}
            )
        return Response(layers[attack_domain])


@extend_schema_view(
    update_any=extend_schema(
        summary="Update local knowledgebase",
        description=textwrap.dedent(
            """
            Connect to remote vulmatch/ctibutler server and update all values from specified knowledgebase
            """
        ),
        request=None,
        responses={
            201: BaseJobSerializer,
            404: DEFAULT_404_ERROR,
        },
    ),
)
class TasksView(viewsets.GenericViewSet):
    serializer_class = BaseJobSerializer
    openapi_tags = ["Tasks"]
    lookup_url_kwarg = "task_id"
    filter_backends = [DjangoFilterBackend, Ordering]
    ordering_fields = ["created"]
    ordering = "created_descending"
    pagination_class = Pagination("jobs")

    valid_knowledge_bases = [
        "cve",
        "capec",
        "ics-attack",
        "mobile-attack",
        "cwe",
        "location",
        "enterprise-attack",
        "atlas",
        "disarm",
    ]

    @extend_schema(
        parameters=[
            OpenApiParameter(
                name="knowledgebase",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.PATH,
                enum=valid_knowledge_bases,
                required=True,
            )
        ]
    )
    @decorators.action(
        methods=["PATCH"],
        detail=False,
        url_path="sync-knowledgebases/(?P<knowledgebase>[^/.]+)",
    )
    def update_any(self, request, knowledgebase=None, *args, **kwargs):
        if knowledgebase not in self.valid_knowledge_bases:
            raise exceptions.NotFound({"error": "unknown knowledgebase"})

        job = Job.objects.create(
            id=uuid.uuid4(),
            type=JobType.SYNC_KNOWLEDGEBASE,
            state=JobState.PROCESSING,
            extra=dict(knowledgebase=knowledgebase),
        )
        t = tasks.update_knowledgebase.si(job.id) | tasks.job_completed_with_error.si(job.id)
        t.apply_async()
        self.kwargs.update(job_id=job.id)
        obj = Job.objects.get(id=job.id)
        s = self.get_serializer(obj)
        return Response(s.data, status=status.HTTP_201_CREATED)


@extend_schema_view(
    list=extend_schema(
        responses={204: {}},
        summary="Check if the service is running",
        description=textwrap.dedent(
            """
        If this endpoint returns a 204, the service is running as expected.
        """
        ),
    ),
    service=extend_schema(
        responses={200: HealthCheckSerializer},
        summary="Check the status of all external dependencies",
        description="Check the status of all external dependencies",
    ),
)
class HealthCheckView(viewsets.ViewSet):
    openapi_tags = ["Server Status"]

    def list(self, request, *args, **kwargs):
        return Response(status=status.HTTP_204_NO_CONTENT)

    @decorators.action(detail=False)
    def service(self, request, *args, **kwargs):
        return Response(status=200, data=self.check_status())

    @staticmethod
    def check_status():
        from txt2stix.credential_checker import check_statuses

        return check_statuses(test_llms=True)
