import logging
from contextlib import contextmanager
from copy import copy, deepcopy
from time import monotonic

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.base import File as DjangoFile
from django.db import transaction
from django.utils import timezone
from dogesec_commons.stixifier.models import Profile
from dogesec_commons.stixifier.stixifier import ReportProperties, StixifyProcessor
from file2txt.parsers.marker_file_parser import MarkerAPIError
from openai import NotFoundError
from requests.exceptions import Timeout as RequestTimeout
from txt2stix.ai_extractor.usage import collect_provider_usage
from txt2stix.catalog_retry import replay_catalog_retries
from txt2stix.retriever import attack_versions
from txt2stix.utils import Txt2StixData

from stixify.web import models
from stixify.web.models import File, Job
from stixify.web.values.values import collect_object_values, replace_object_values
from stixify.worker import pdf_converter, reprocess_checkpoint
from stixify.worker.pdf_fallback_budget import (
    PDFConversionBudgetExceeded, PDFProviderBillingLimit, PDFProviderTimeout,
)
from stixify.worker.report_completion import schedule_hosted_stage
from stixify.worker.upload_lock import upload_lock


class ReportStageTimeout(TimeoutError):
    @property
    def stage(self):
        return self.args[0]

    def __str__(self):
        return f"Report processing exceeded its deadline during {self.stage}. You can retry the report."


class ReportModelUnavailable(RuntimeError):
    def __str__(self):
        return "The extraction profile uses an AI model that is unavailable. Contact support to update the profile before retrying."


@contextmanager
def _time_stage(job_id, file_id, stage):
    started = monotonic()
    succeeded = False
    try:
        yield
        succeeded = True
    except SoftTimeLimitExceeded as exc:
        raise ReportStageTimeout(stage) from exc
    except NotFoundError as exc:
        if stage == "txt2stix" and exc.code == "model_not_found":
            raise ReportModelUnavailable() from exc
        raise
    finally:
        logging.info(
            "Job %s file %s stage=%s elapsed_seconds=%.3f succeeded=%s",
            job_id, file_id, stage, monotonic() - started, succeeded,
        )


def _update_reprocess_progress(job, file_id, error=None):
    progress = job.extra["progress"]
    if error is None:
        progress["processed_items"] += 1
    else:
        progress["failed_processes"] += 1
        progress["errors"].append(
            {"file_id": str(file_id), "message": error}
        )
        if progress["failed_processes"] >= settings.REPROCESS_MAX_FAILED_PROCESSES:
            progress["stopped_early"] = True
            progress["stop_reason"] = "failure_limit_reached"
    progress["unprocessed_items"] = max(
        0,
        progress["total_items"]
        - progress["processed_items"]
        - progress["failed_processes"],
    )


def _reprocess_skips_extraction(job):
    value = (job.extra or {}).get("skip_extraction")
    # Existing jobs stored DRF booleans as strings.
    return value is True or value == "True"


def _reprocess_checkpoints_enabled(file):
    if settings.REPROCESS_STAGE_CHECKPOINTS:
        return True
    identity = settings.REPROCESS_CHECKPOINT_PILOT_IDENTITY
    label = settings.REPROCESS_CHECKPOINT_PILOT_LABEL
    return bool(identity and label and file.identity_id == identity and label in file.labels)


def _use_local_pdf(file, profile):
    if file.mode != "pdf" or str(profile.id) not in settings.LOCAL_PDF_PROFILE_IDS:
        return False
    identity = settings.LOCAL_PDF_PILOT_IDENTITY
    label = settings.LOCAL_PDF_PILOT_LABEL
    if not identity and not label:
        return True
    return bool(identity and label and file.identity_id == identity and label in file.labels)


@contextmanager
def _track_extraction_usage(job):
    totals = {}

    def record(usage):
        key = (usage["provider"], usage["model"])
        total = totals.setdefault(key, {
            "provider": key[0], "model": key[1], "responses": 0,
            "input_tokens": 0, "output_tokens": 0,
            "cached_input_tokens": 0, "responses_with_cached_tokens": 0,
        })
        total["responses"] += 1
        total["input_tokens"] += usage["input_tokens"]
        total["output_tokens"] += usage["output_tokens"]
        if "cached_input_tokens" in usage:
            total["cached_input_tokens"] += usage["cached_input_tokens"]
            total["responses_with_cached_tokens"] += 1

    try:
        with collect_provider_usage(record):
            yield
    finally:
        if totals:
            job.extra = job.extra or {}
            previous = {
                (item["provider"], item["model"]): item
                for item in job.extra.get("extraction_provider_usage", [])
            }
            for key, total in totals.items():
                if key in previous:
                    for field in ("responses", "input_tokens", "output_tokens",
                                  "cached_input_tokens", "responses_with_cached_tokens"):
                        total[field] += previous[key][field]
                previous[key] = total
            job.extra["extraction_provider_usage"] = list(previous.values())


def _set_import_stage(job, file, stage):
    if job.type != models.JobType.IMPORT_FILE:
        return
    extra = {**(job.extra or {}), "report_stage": stage}
    if Job.objects.filter(pk=job.pk, state=models.JobState.PROCESSING).update(extra=extra):
        job.extra = extra
        transaction.on_commit(lambda: schedule_hosted_stage(job.pk, file, stage), robust=True)


def _replay_obstracts(processor, file):
    # Keep this policy on the file so subsequent retries and reprocessing
    # cannot fall through to extraction, even with a different job profile.
    # Hosted TAXII must gate the entire graph until the final source check commits.
    processor.extra_data["_obstracts_import"] = True
    raw = file.txt2stix_data
    if not isinstance(raw, dict) or not ({"extractions", "content_check"} & raw.keys()):
        raise ValueError("Missing saved Obstracts extraction")
    if raw.keys() - Txt2StixData.model_fields.keys():
        raise ValueError("Unsupported Obstracts extraction schema")
    data = Txt2StixData.model_validate(deepcopy(raw))
    if data.extractions is None and data.content_check is None:
        raise ValueError("Invalid saved Obstracts extraction")
    with file.markdown_file.open("rb") as markdown:
        processor.output_md = markdown.read().decode()
    if not processor.output_md.strip():
        raise ValueError("Empty Obstracts Markdown")

    profile = copy(processor.profile)
    profile.ai_settings_extractions = []
    profile.ai_settings_relationships = None
    profile.ai_content_check_provider = None
    # txt2stix would infer a missing flow if either option were enabled.
    profile.ai_create_attack_flow = bool(data.attack_flow)
    profile.ai_create_attack_navigator_layer = False
    items = [item for group in (data.extractions or {}).values() for item in group]
    extracted = {}
    for item in items:
        key = item.get("id")
        if not isinstance(key, str) or not key or key in extracted:
            raise ValueError("Invalid saved Obstracts extraction ID")
        extracted[key] = item
    # txt2stix clears previous errors and tries each observable again. Keep
    # the distinction between missing source objects and new replay failures.
    source_errors = {key: item["error"] for key, item in extracted.items() if item.get("error")}
    profile.extractions = sorted({item["type"] for item in items})
    processor.profile = profile
    # The library's relationship loop logs the payload and ignores errors.
    # Rebuild explicitly and only accept endpoints from this bundle.
    saved = data.relationships
    flow = deepcopy(data.attack_flow)
    # txt2stix replaces layers while building a flow. Preserve saved scores,
    # comments and versions, including layers saved without a flow.
    layers = data.navigator_layer
    domains = set()
    versions = {}
    for layer in layers or []:
        domain = layer.get("domain")
        if domain not in {"enterprise-attack", "ics-attack", "mobile-attack"} or domain in domains:
            raise ValueError("Invalid saved Navigator domain")
        domains.add(domain)
        version = layer.get("versions", {}).get("attack")
        if version is not None:
            versions[domain.removesuffix("-attack")] = version
        if not isinstance(layer.get("techniques"), list) or any(
            not isinstance(item, dict) or not isinstance(item.get("techniqueID"), str)
            for item in layer["techniques"]
        ):
            raise ValueError("Invalid saved Navigator techniques")
        metadata = [m for m in layer.get("metadata", []) if m.get("name") != "report_id"]
        layer["metadata"] = [*metadata, {"name": "report_id", "value": file.report_id}]
    data.relationships = {}
    # Match techniques and tactics to the original taxonomy. For example,
    # an 18.0 defense-evasion selection cannot be validated against 19.1.
    with attack_versions(versions), replay_catalog_retries():
        processor.txt2stix(data, strict=True)
    data.relationships = saved
    if layers is not None:
        data.navigator_layer = layers
    if data.attack_flow != flow:
        raise ValueError("Unable to replay saved ATT&CK artifacts")
    bundler = processor.bundler
    ids = {obj["id"] for obj in bundler.bundle.objects}
    unresolved = set()
    for key, item in extracted.items():
        if item.get("error"):
            if key not in source_errors or key in bundler.id_map:
                raise ValueError("Unable to rebuild saved Obstracts objects")
            item["error"] = source_errors[key]
            unresolved.add(key)
        elif key not in bundler.id_map:
            raise ValueError("Missing replayed Obstracts object")

    skipped = 0
    for relation in (saved or {}).get("relationships", []):
        endpoints = (relation["source_ref"], relation["target_ref"])
        for key in endpoints:
            if key in unresolved:
                continue
            refs = bundler.id_map.get(key)
            if key not in extracted or not refs or not ids.issuperset(refs):
                raise ValueError("Unresolved saved Obstracts relationship")
        # The source bundler omitted these edges. Preserve the saved row in
        # the analysis, but never invent a graph endpoint for a failed item.
        if unresolved.intersection(endpoints):
            skipped += 1
            continue
        bundler.add_ai_relationship(relation)
    if unresolved:
        logging.warning(
            "Obstracts replay retained source errors file=%s unresolved_items=%d omitted_edges=%d",
            file.id, len(unresolved), skipped,
        )


def _process_file(processor, job, file):
    profile = processor.profile
    fingerprint = None
    skip_extraction = _reprocess_skips_extraction(job)
    is_reprocess = job.type == models.JobType.REPROCESS_FILES

    if file.obstracts_post_id:
        with _time_stage(job.id, file.id, "obstracts_replay"):
            _replay_obstracts(processor, file)
    elif is_reprocess and skip_extraction:
        with file.markdown_file.open("rb") as markdown:
            processor.output_md = markdown.read().decode()
        if not file.txt2stix_data:
            raise Exception("no existing extraction data to use for reprocess with skip_extraction=true")
        txt2stix_data = Txt2StixData.model_validate(file.txt2stix_data)
        with _time_stage(job.id, file.id, "bundle_from_saved_extraction"):
            processor.txt2stix(txt2stix_data)
    else:
        local_pdf_enabled = _use_local_pdf(file, profile)
        markdown = extraction = None
        if (
            is_reprocess and _reprocess_checkpoints_enabled(file)
            and file.mode == file.process_mode and not profile.extract_text_from_image
            and profile.ignore_image_refs
        ):
            with _time_stage(job.id, file.id, "load_checkpoint"):
                converter_version = None
                if local_pdf_enabled:
                    from stixify.worker.local_pdf import LOCAL_PDF_CHECKPOINT_VERSION

                    converter_version = LOCAL_PDF_CHECKPOINT_VERSION
                fingerprint = reprocess_checkpoint.checkpoint_fingerprint(
                    processor, pdf_converter_version=converter_version,
                )
                markdown, extraction = reprocess_checkpoint.load_checkpoint(file, job, fingerprint)
        if markdown is None:
            _set_import_stage(job, file, "converting")
            with _time_stage(job.id, file.id, "file2txt"):
                if local_pdf_enabled:
                    from stixify.worker.local_pdf import convert_opted_in_pdf

                    backend = convert_opted_in_pdf(processor, job.id, file.id, settings.GOOGLE_VISION_API_KEY)
                    logging.info("PDF conversion job=%s backend=%s", job.id, backend)
                else:
                    try:
                        processor.file2txt()
                    except MarkerAPIError as exc:
                        if file.mode == "pdf":
                            if (
                                isinstance(exc.__cause__, RequestTimeout)
                                or str(exc) == "Timed out waiting for Marker conversion"
                            ):
                                raise PDFProviderTimeout() from exc
                            if str(exc).startswith("HTTP 402:"):
                                raise PDFProviderBillingLimit() from None
                        raise
            if fingerprint is not None:
                reprocess_checkpoint.save_checkpoint(file, job, fingerprint, processor.output_md)
        else:
            processor.output_md = markdown
        if extraction is None:
            _set_import_stage(job, file, "extracting")
            with _time_stage(job.id, file.id, "txt2stix"), _track_extraction_usage(job):
                processor.txt2stix()
        else:
            with _time_stage(job.id, file.id, "bundle_from_checkpoint"):
                processor.txt2stix(extraction)
        if fingerprint is not None:
            reprocess_checkpoint.save_checkpoint(
                file, job, fingerprint, processor.output_md, processor.txt2stix_data
            )

    _set_import_stage(job, file, "publishing")
    with _time_stage(job.id, file.id, "write_bundle"):
        processor.write_bundle(processor.bundler)
    return fingerprint


def process_post_impl(job_id, file_id=None, *args):
    from stixify.worker.tasks import TERMINAL_STATES, claim_report_import, claim_withdrawal_rebuild, finish_job

    job = Job.objects.get(id=job_id)
    if job.state in TERMINAL_STATES:
        return job_id
    if (job.extra or {}).get("withdrawal_operation_id"):
        if not claim_withdrawal_rebuild(job, timezone.now()):
            return job_id
    if job.type == models.JobType.IMPORT_FILE:
        worker_started = timezone.now()
        if not claim_report_import(job, worker_started):
            return job_id
        logging.info(
            "Job %s file %s stage=queue elapsed_seconds=%.3f",
            job.id, job.file_id, (worker_started - job.run_datetime).total_seconds(),
        )
    detached_reprocess = (
        job.type == models.JobType.REPROCESS_FILES and file_id is not None
    )
    if detached_reprocess:
        progress = job.extra["progress"]
        if progress["failed_processes"] >= settings.REPROCESS_MAX_FAILED_PROCESSES:
            progress["stopped_early"] = True
            progress["stop_reason"] = "failure_limit_reached"
            job.save(update_fields=["extra"])
            finish_job(job_id)
            return job_id
        progress["current_file_id"] = str(file_id)
        progress["current_index"] = (
            progress["processed_items"] + progress["failed_processes"]
        )
        file = None
    else:
        file = job.file
    try:
        if detached_reprocess:
            file = File.objects.get(pk=file_id)
        if job.type != models.JobType.IMPORT_FILE:
            job.state = models.JobState.PROCESSING
            job.save()
        from stixify.web.withdrawals import require_current_rebuild_job, require_current_report_publication

        require_current_rebuild_job(file, job)
        processing_profile = file.profile
        if job.type == models.JobType.REPROCESS_FILES and (job.extra or {}).get(
            "profile_id"
        ):
            processing_profile = Profile.objects.get(pk=job.extra["profile_id"])
        with _time_stage(job.id, file.id, "load_input"):
            reuse_extraction = file.obstracts_post_id or (
                job.type == models.JobType.REPROCESS_FILES
                and _reprocess_skips_extraction(job)
            )
            # The processor materializes its input in the constructor. A graph-only
            # replay consumes saved Markdown and extraction data instead.
            input_file = (
                ContentFile(b"", name="saved-extraction") if reuse_extraction else file.process_file
            )
            processor = StixifyProcessor(
                input_file,
                processing_profile,
                job_id=job.id,
                file2txt_mode=file.process_mode,
                report_id=file.id,
            )
        external_refs = [
            dict(
                source_name="stixify_profile_id",
                external_id=str(processing_profile.id),
            )
        ]
        for source in file.sources or []:
            source_ref = dict(source_name="stixify_source")
            if source.startswith("http://") or source.startswith("https://"):
                source_ref.update(url=source)
            else:
                source_ref.update(description=source)
            external_refs.append(source_ref)

        report_props = ReportProperties(
            name=file.name,
            identity=file.identity.identity,
            tlp_level=file.tlp_level,
            confidence=file.confidence,
            labels=file.labels,
            created=file.created,
            kwargs=dict(
                external_references=external_refs,
                admiralty_source_reliability=file.admiralty_source_reliability,
                admiralty_information_credibility=file.admiralty_information_credibility,
                pap_level=file.pap_level,
            ),
        )
        processor.setup(
            report_prop=report_props, extra=dict(_stixify_file_id=str(file.id))
        )

        checkpoint_fingerprint = _process_file(processor, job, file)

        def persist_metadata():
            new_profile_id = (job.extra or {}).get("profile_id")
            if new_profile_id:
                file.profile_id = new_profile_id
                file.save(update_fields=["profile"])
            file.set_txt2stix_data(processor.txt2stix_data)
            if file.obstracts_post_id:
                return
            with _time_stage(job.id, file.id, "embedding"):
                file.create_embedding(include_non_incident=settings.CREATE_EMBEDDING_INCLUDE_NON_INCIDENT)

        with transaction.atomic():
            # Serialize publications of the same file without holding the global
            # Arango upload slot during PostgreSQL metadata or artifact writes.
            previous = File.objects.select_for_update().only(
                "txt2stix_data", "tlp_level", "identity_id", "original_sha256",
            ).get(pk=file.id)
            require_current_report_publication(previous, file, job)
            if job.type == models.JobType.REPROCESS_FILES and (previous.txt2stix_data or {}).get("pending_cve_ids"):
                from dogesec_commons.stixifier.cve_reconciliation import extracted_cves

                # Older graph versions can still contain the provisional
                # objects. Keep their CVEs eligible for the daily cleanup.
                data = processor.txt2stix_data
                active_cves = extracted_cves({"extractions": data.extractions})
                previous_pending = set(previous.txt2stix_data["pending_cve_ids"])
                pending = set(data.pending_cve_ids or ()) | (previous_pending & active_cves.keys())
                data.pending_cve_ids = sorted(pending) or None
            if detached_reprocess:
                with _time_stage(job.id, file.id, "persist_file"):
                    persist_metadata()
                if checkpoint_fingerprint is not None:
                    models.ReprocessCheckpoint.objects.filter(
                        file=file, job=job, fingerprint=checkpoint_fingerprint,
                    ).delete()

            with _time_stage(job.id, file.id, "arango_upload_with_lock"):
                with upload_lock(job.id), collect_object_values(file.id) as object_values:
                    with _time_stage(job.id, file.id, "arango_upload"):
                        if detached_reprocess:
                            def finalize_index(_service):
                                with _time_stage(job.id, file.id, "object_values"):
                                    replace_object_values(file, object_values)

                            processor.upload_to_arango(after_upload=finalize_index)
                        else:
                            processor.upload_to_arango()

            with _time_stage(job.id, file.id, "persist_file"):
                if not detached_reprocess:
                    persist_metadata()

                if job.type == models.JobType.IMPORT_FILE and not file.obstracts_post_id:
                    file.markdown_file.save("markdown.md", processor.md_file.open(), save=True)
                    models.FileImage.objects.filter(report=file).delete()

                    for image in processor.md_images:
                        models.FileImage.objects.create(
                            report=file, file=DjangoFile(image, image.name), name=image.name
                        )
                    if processing_profile.generate_pdf:
                        converted_file_path = processor.tmpdir / "converted_pdf.pdf"
                        with _time_stage(job.id, file.id, "pdf_conversion"):
                            pdf_converter.make_conversion(processor.filename, converted_file_path)
                        file.pdf_file.save(
                            converted_file_path.name, open(converted_file_path, mode="rb")
                        )
                    file.save(update_fields=['markdown_file', 'pdf_file'])

            if not detached_reprocess:
                with _time_stage(job.id, file.id, "object_values"):
                    replace_object_values(file, object_values)
                if checkpoint_fingerprint is not None:
                    models.ReprocessCheckpoint.objects.filter(
                        file=file, job=job, fingerprint=checkpoint_fingerprint,
                    ).delete()
    except Exception as e:
        error = str(e)
        job.error = "failed to process file"
        if error:
            job.error += f": {error}"
        job.extra = job.extra or {}
        if isinstance(e, ReportStageTimeout):
            job.extra.setdefault("failure", {"code": "stage_deadline_exceeded", "stage": e.stage})
        elif isinstance(e, ReportModelUnavailable):
            job.extra.setdefault("failure", {"code": "model_unavailable", "stage": "txt2stix"})
        elif isinstance(e, PDFProviderTimeout):
            job.extra.setdefault("failure", {"code": "pdf_provider_timeout", "stage": "file2txt"})
        elif isinstance(e, PDFProviderBillingLimit):
            job.extra.setdefault("failure", {"code": "pdf_provider_billing_limit", "stage": "file2txt"})
        elif isinstance(e, PDFConversionBudgetExceeded):
            job.extra.setdefault("failure", {"code": "pdf_fallback_budget_exceeded", "stage": "file2txt"})
        else:
            job.extra.setdefault("failure", {"code": "file_processing_failed"})
        if detached_reprocess:
            _update_reprocess_progress(job, file_id, job.error)
        logging.error(job.error)
        logging.exception(e)
    else:
        if detached_reprocess:
            _update_reprocess_progress(job, file_id)
    job.save(update_fields=["error", "extra"])
    if (
        not detached_reprocess
        or job.extra["progress"]["unprocessed_items"] == 0
        or job.extra["progress"]["stopped_early"]
    ):
        finish_job(job_id)
    return job_id
