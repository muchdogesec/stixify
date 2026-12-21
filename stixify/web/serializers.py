from hashlib import file_digest
from enum import StrEnum, auto
import logging
import re
from django.core.validators import RegexValidator
from urllib.parse import urlparse
from rest_framework import serializers, validators
from dogesec_commons.utils.serializers import JSONSchemaSerializer

from dogesec_commons.stixifier.models import Profile
from .models import File, FileImage, Job
from django.core.exceptions import ObjectDoesNotExist
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
import file2txt.parsers.core as f2t_core
from rest_framework.exceptions import ValidationError
from django.utils.translation import gettext_lazy
from django.core.files.base import ContentFile
import tempfile
from pathlib import Path

F2T_PARSERS = list(f2t_core.BaseParser.PARSERS.keys())
F2T_PARSERS.append("mhtml-pdf")

class RelatedObjectField(serializers.RelatedField):
    lookup_key = 'pk'
    default_error_messages = {
        'required': _('This field is required.'),
        'does_not_exist': _('Invalid {lookup_key} "{lookup_value}" - object does not exist.'),
        'incorrect_type': _('Incorrect type. Expected valid {lookup_key} value, received "{lookup_value}", type: {data_type}.'),
    }
    def __init__(self, /, serializer, use_raw_value=False, **kwargs):
        self.internal_serializer: serializers.Serializer = serializer
        self.use_raw_value = use_raw_value
        super().__init__(**kwargs)
        serializer.parent = self.root

    def to_internal_value(self, data):
        try:
            instance = self.get_queryset().get(**{self.lookup_key: data})
            if self.use_raw_value:
                return data
            return instance
        except ObjectDoesNotExist as e:
            self.fail('does_not_exist', lookup_value=data, lookup_key=self.lookup_key)
        except BaseException as e:
            logging.exception(e)
            self.fail('incorrect_type', data_type=type(data), lookup_value=data, lookup_key=self.lookup_key)
        
    def to_representation(self, value):
        return self.internal_serializer.to_representation(value)

class CharacterSeparatedField(serializers.ListField):
    def __init__(self, *args, **kwargs):
        self.separator = kwargs.pop("separator", ",")
        super().__init__(*args, **kwargs)

    def to_internal_value(self, data):
        retval = []
        for s in data:
            retval.extend(s.split(self.separator))
        return super().to_internal_value(retval)


class IdentityIDField(serializers.PrimaryKeyRelatedField):
    def __init__(self, **kwargs):
        from dogesec_commons.identity.models import Identity
        super().__init__(
            queryset=Identity.objects,
            error_messages={
                "required": gettext_lazy("This field is required."),
                "does_not_exist": gettext_lazy(
                    'Invalid identity with id "{pk_value}" - object does not exist.'
                ),
                "incorrect_type": gettext_lazy(
                    "Incorrect type. Expected identity id (uuid), received {data_type}."
                ),
            },
            **kwargs,
        )

    def to_internal_value(self, data):
        return super().to_internal_value(data).pk

    def to_representation(self, value):
        if isinstance(value, str):
            return value
        return super().to_representation(value)

class ReportIDField(serializers.CharField):
    def to_internal_value(self, data: str):
        if not data.startswith('report--'):
            raise ValidationError("invalid STIX Report ID, must be in format `report--{UUID}`")
        data = data.replace("report--", "")
        return serializers.UUIDField().to_internal_value(data)
    
    def to_representation(self, value):
        return "report--"+serializers.UUIDField().to_representation(value)

class LabelField(serializers.CharField):
    default_error_messages = {
        "invalid": _(
            "Enter a valid label. Each label segment may contain only letters, numbers, "
            "underscores, or hyphens, and nested labels must be separated by periods "
            '(for example, "label" or "parent.child").'
        ),
    }
    def __init__(self, **kwargs):
        super().__init__(**kwargs)

        validator = RegexValidator(
            re.compile(r"^[-a-zA-Z0-9_]+(?:\.[-a-zA-Z0-9_]+)*$"),
            message=self.error_messages["invalid"],
        )
        self.validators.append(validator)

class FileSerializer(serializers.ModelSerializer):
    id = serializers.UUIDField(read_only=True)
    report_id = ReportIDField(source='id', help_text="If you want to define the UUID of the STIX Report object you can use this property. Pass the entire report id, e.g. `report--26dd4dcb-0ebc-4a71-8d37-ffd88faed163`. The UUID part will also be used for the file ID. If not passed, this UUID will be randomly generated. Must be unique.", validators=[
        validators.UniqueValidator(queryset=File.objects.all()),
    ], required=False)
    identity_id = IdentityIDField(help_text="The ID of the Identity you want to use as the `created_by_ref` for the STIX Report object created. This must be the ID of an existing Identity in the system. Use the POST Identity object to add a new Identity.")
    mimetype = serializers.CharField(read_only=True)
    profile_id =  RelatedObjectField(serializer=serializers.UUIDField(help_text="The ID of the use you want to use to process the file. This is a UUIDv4, e.g. `52d95ee7-14a7-4b0d-962f-1227f1d5b208`. Check the Profile endpoints for more info about Profiles."), use_raw_value=True, queryset=Profile.objects)
    mode = serializers.ChoiceField(choices=F2T_PARSERS, help_text="Generally the mode should match the filetype of file selected. Except for HTML documents where you can use html mode (processes entirety of HTML page) and html_article mode (where only the article on the page will be processed) to control the markdown output created. This is a file2txt setting.")
    download_url = serializers.FileField(source='file', use_url=True, read_only=True, allow_null=True)
    file = serializers.FileField(write_only=True, help_text="This is the file to be processed. The mimetype of the file uploaded must match that expected by the `mode` selected.")
    ai_describes_incident = serializers.BooleanField(required=False, read_only=True, allow_null=True)
    ai_incident_summary = serializers.CharField(required=False, read_only=True, allow_null=True)
    ai_incident_classification = serializers.ListField(required=False, read_only=True, allow_null=True)
    summary = serializers.CharField(read_only=True, required=False, allow_null=True)
    archived_pdf = serializers.FileField(use_url=True, read_only=True, allow_null=True)
    labels = CharacterSeparatedField(required=False, default=list, help_text="Labels must contain only lowercase letters, numbers, and hyphens. Separate multiple labels with commas.", child=LabelField(max_length=256), max_length=32)
    sources = CharacterSeparatedField(required=False, allow_null=True, help_text="You can use this to add one or more sources to the `external_references` property of the Report object created. Sources must be valid URLs. Separate multiple sources with commas.", child=serializers.URLField(max_length=1024), max_length=32)
    confidence = serializers.IntegerField(
        required=False,
        allow_null=True,
        min_value=0,
        max_value=100,
        help_text="A value between `0`-`100`. This value is determined by the content check module of the profile used to process the file. If a confidence value is set on the File object, that value will be used instead.",
    )
    created = serializers.DateTimeField(required=False, help_text="Set the `created` time of the STIX Report object generated for this File. If not passed, the time the File was uploaded will be used. This cannot be changed once the File has been created.")

    class Meta:
        model = File
        exclude = ['profile', "markdown_file", "txt2stix_data", "pdf_file", "identity", "embedding", "original_sha256"]
        read_only_fields = ["added", "updated"]

    def validate(self, attrs):
        return super().validate(attrs)

    def create(self, validated_data):
        # Extract the uploaded file
        uploaded_file = validated_data.get('file')
        mode = validated_data.get('mode')
        uploaded_file.seek(0)
        validated_data["original_sha256"] = file_digest(uploaded_file, "sha256").hexdigest()
        uploaded_file.seek(0)

        # Handle mhtml-pdf conversion
        if mode == 'mhtml-pdf':
            from stixify.worker import pdf_converter

            # Save uploaded file to temporary location
            with tempfile.NamedTemporaryFile(delete=True, suffix='.mhtml') as temp_file:
                for chunk in uploaded_file.chunks():
                    temp_file.write(chunk)
                temp_path = Path(temp_file.name)

                # Convert mhtml to pdf
                pdf_bytes = pdf_converter.convert_mhtml_to_pdf(temp_path)
                # Replace the file with the converted PDF
                pdf_filename = uploaded_file.name.rsplit('.', 1)[0] + '.pdf'
                validated_data['pdf_file'] = ContentFile(pdf_bytes, name=pdf_filename)
        return super().create(validated_data)


class ExactFileMatchSerializer(serializers.ModelSerializer):
    class Meta:
        model = File
        fields = ["id"]


class ExactFileGroupSerializer(serializers.Serializer):
    file_ids = serializers.ListField(child=serializers.UUIDField(), min_length=2, max_length=32)


class ExactFileGroupsSerializer(serializers.Serializer):
    groups = ExactFileGroupSerializer(many=True)


class FilePatchSerializer(FileSerializer):
    class Meta:
        model = File
        fields = ["name", "labels", "sources"]

    def validate(self, attrs):
        if not attrs:
            raise ValidationError(
                "At least one of `name`, `labels`, or `sources` must be provided."
            )
        return super().validate(attrs)

class ImageSerializer(serializers.ModelSerializer):
    url = serializers.SerializerMethodField()
    class Meta:
        model = FileImage
        fields = ["name", "url"]

    @extend_schema_field(serializers.CharField())
    def get_url(self, instance):
        request = self.context.get('request')
        if instance.file and hasattr(instance.file, 'url'):
            photo_url = instance.file.url
            return request.build_absolute_uri(photo_url)
        return None


class BaseJobSerializer(serializers.ModelSerializer):
    class Meta:
        model = Job
        exclude = []

class JobSerializer(BaseJobSerializer):
    file = RelatedObjectField(read_only=True,  serializer=FileSerializer(allow_null=True), required=False,)


class AttackNavigatorSerializer(serializers.Serializer):
    mobile = serializers.BooleanField(default=False)
    ics = serializers.BooleanField(default=False)
    enterprise = serializers.BooleanField(default=False)

class ReprocessSingleFileSerializer(serializers.Serializer):
    profile_id = RelatedObjectField(serializer=serializers.UUIDField(help_text="The ID of the use you want to use to process the file. This is a UUIDv4, e.g. `52d95ee7-14a7-4b0d-962f-1227f1d5b208`. Check the Profile endpoints for more info about Profiles."), use_raw_value=True, queryset=Profile.objects, required=False, default=None)
    skip_extraction = serializers.BooleanField(
        write_only=True,
        default=True,
        help_text="Default true. If false, the extraction process will be run again on the file.",
    )

    def validate(self, attrs):
        profile_id = attrs.get("profile_id", None)
        if profile_id and attrs["skip_extraction"]:
            raise serializers.ValidationError(
                {
                    "non_field_errors": [
                        "Cannot specify profile_id when skip_extraction is true (or not set)"
                    ]
                }
            )
        if not profile_id and not attrs["skip_extraction"]:
            raise serializers.ValidationError(
                {
                    "non_field_errors": [
                        "Must specify profile_id when skip_extraction is false"
                    ]
                }
            )
        return super().validate(attrs)


class ReprocessFilesSerializer(ReprocessSingleFileSerializer):
    file_ids = serializers.ListField(
        child=serializers.UUIDField(),
        required=False,
        help_text="IDs of the Files to reprocess.",
    )
    identity_id = IdentityIDField(
        required=False,
        help_text="Reprocess Files owned by this Identity.",
    )
    added_after = serializers.DateTimeField(
        required=False,
        help_text="Only reprocess Files added at or after this time.",
    )
    added_before = serializers.DateTimeField(
        required=False,
        help_text="Only reprocess Files added at or before this time.",
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if not attrs.get("file_ids") and not attrs.get("identity_id"):
            raise serializers.ValidationError(
                {
                    "non_field_errors": [
                        "At least one of file_ids or identity_id must be provided"
                    ]
                }
            )
        if (
            attrs.get("added_after")
            and attrs.get("added_before")
            and attrs["added_after"] > attrs["added_before"]
        ):
            raise serializers.ValidationError(
                {
                    "non_field_errors": [
                        "added_after cannot be later than added_before"
                    ]
                }
            )
        return attrs


class AttackNavigatorDomainSerializer(JSONSchemaSerializer):
    json_schema = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "title": "MITRE ATT&CK Navigator Layer v4.5",
        "type": "object",
        "required": ["version", "name", "domain", "techniques"],
        "properties": {
            "version": {"type": "string", "enum": ["4.5"]},
            "name": {"type": "string"},
            "domain": {
                "type": "string",
                "enum": ["enterprise-attack", "mobile-attack", "ics-attack"],
            },
            "description": {"type": "string"},
            "gradient": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["color", "minValue", "maxValue"],
                    "properties": {
                        "color": {"type": "string", "pattern": "^#[0-9A-Fa-f]{6}$"},
                        "minValue": {"type": "number"},
                        "maxValue": {"type": "number"},
                    },
                },
            },
            "legendItems": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string"},
                        "color": {"type": "string", "pattern": "^#[0-9A-Fa-f]{6}$"},
                        "value": {"type": "number"},
                    },
                },
            },
            "showTacticsRowBackground": {"type": "boolean"},
            "techniques": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["techniqueID"],
                    "properties": {
                        "techniqueID": {"type": "string"},
                        "score": {"type": ["number", "null"]},
                        "color": {"type": "string", "pattern": "^#[0-9A-Fa-f]{6}$"},
                        "comment": {"type": "string"},
                        "enabled": {"type": "boolean"},
                        "links": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "href": {"type": "string", "format": "uri"},
                                    "text": {"type": "string"},
                                },
                                "required": ["href", "text"],
                            },
                        },
                    },
                    "additionalProperties": False,
                },
            },
            "tacticUseIds": {"type": "array", "items": {"type": "string"}},
            "filters": {
                "type": "object",
                "properties": {
                    "includeSubtechniques": {"type": "boolean"},
                    "showOnlyVisibleTechniques": {"type": "boolean"},
                },
            },
        },
        "additionalProperties": True,
    }


class HealthCheckChoices(StrEnum):
    AUTHORIZED = auto()
    UNAUTHORIZED = auto()
    UNSUPPORTED = auto()
    NOT_CONFIGURED = "not-configured"
    UNKNOWN = auto()
    OFFLINE = auto()

class HealthCheckChoiceField(serializers.ChoiceField):
    def __init__(self, **kwargs):
        choices = [m.value for m in HealthCheckChoices]
        super().__init__(choices, **kwargs)

class HealthCheckLLMs(serializers.Serializer):
    openai = HealthCheckChoiceField()
    deepseek = HealthCheckChoiceField()
    anthropic = HealthCheckChoiceField()
    gemini = HealthCheckChoiceField()
    openrouter = HealthCheckChoiceField()

class HealthCheckSerializer(serializers.Serializer):
    ctibutler = HealthCheckChoiceField()
    vulmatch = HealthCheckChoiceField()
    btcscan = HealthCheckChoiceField()
    binlist = HealthCheckChoiceField()
    llms = HealthCheckLLMs()
