from django.conf import settings
from dogesec_commons.stixifier.cve_reconciliation import reconcile_cve_reports, replace_report_graph

from stixify.web.models import File
from stixify.web.values.values import collect_object_values, replace_object_values
from stixify.worker.upload_lock import upload_lock


def _publish(file, collection, objects, revisions):
    file.save(update_fields=["updated", "modified"])
    with upload_lock(f"cve-reconciliation:{file.id}"), collect_object_values(file.id) as values:
        replace_report_graph(
            file, collection, {"_stixify_file_id": str(file.id)},
            objects, revisions, lambda _: replace_object_values(file, values),
        )


def reconcile_cves(*, backfill=False, dry_run=False, report_ids=None):
    files = File.objects.filter(txt2stix_data__isnull=False)
    if not backfill:
        files = files.filter(txt2stix_data__pending_cve_ids__isnull=False)
    if report_ids:
        files = files.filter(pk__in=report_ids)
    return reconcile_cve_reports(
        files, lambda file: settings.ARANGODB_COLLECTION, _publish, dry_run=dry_run,
    )
