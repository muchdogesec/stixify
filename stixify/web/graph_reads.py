"""Apply Stixify's report provenance to shared STIX graph queries."""
from functools import wraps

from django.conf import settings
from django.db import transaction
from dogesec_commons.objects import views
from dogesec_commons.objects.helpers import ArangoDBHelper

from stixify.web.withdrawals import lock_file_for_report_mutation, public_historical_report_ids, restricted_graph_report_ids


class StixifyGraphReads:
    def read_graph(self, request):
        visible_to = request.query_params.get("visible_to")
        excluded = restricted_graph_report_ids(visible_to)
        return ArangoDBHelper(
            settings.VIEW_NAME, request, excluded_report_ids=excluded,
            historical_report_eligibility=public_historical_report_ids if visible_to and excluded else None,
        )


class StixifyObjectsView(StixifyGraphReads, views.ObjectsWithReportsView):
    @transaction.atomic
    @wraps(views.ObjectsWithReportsView.destroy_in_report)
    def destroy_in_report(self, request, *args, object_id=None, report_id=None, **kwargs):
        lock_file_for_report_mutation(report_id.removeprefix("report--"), missing_ok=True)
        return super().destroy_in_report(request, *args, object_id=object_id, report_id=report_id, **kwargs)

    @transaction.atomic
    @wraps(views.ObjectsWithReportsView.delete_multi)
    def delete_multi(self, request, *args, report_id=None, **kwargs):
        lock_file_for_report_mutation(report_id.removeprefix("report--"), missing_ok=True)
        return super().delete_multi(request, *args, report_id=report_id, **kwargs)


class StixifySCOView(StixifyGraphReads, views.SCOView):
    pass


class StixifySDOView(StixifyGraphReads, views.SDOView):
    pass


class StixifySMOView(StixifyGraphReads, views.SMOView):
    pass


class StixifySROView(StixifyGraphReads, views.SROView):
    pass
