"""
URL configuration for stixify project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.conf import settings
from django.contrib import admin
from django.urls import path, include
from rest_framework import routers
from dogesec_commons.stixifier.views import ProfileView, ExtractorsView
from stixify.web.topics import TopicView, internal_topic_evidence
from stixify.web.obstracts import ingest
from stixify.web import graph_reads
from stixify.web.withdrawal_status import internal_withdrawal_status
from stixify.web.withdrawal_private_pdf import internal_withdrawal_pdf
from .web.views import FileView, JobView, ReportView, SchemaViewCached, HealthCheckView, TasksView
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from django.conf.urls.static import static
from stixify.web.identities import IdentityView
from stixify.web.values import SDOValueView, SCOValueView, statistics

from django.http import JsonResponse
def handler404(*args, **kwargs):
    return JsonResponse(dict(code=404, message='non-existent page'), status=404)

def handler500(*args, **kwargs):
    return JsonResponse(dict(code=500, message='internal server error'), status=500)


API_VERSION = "v1"

router = routers.SimpleRouter(use_regex_path=True)
# profile view
router.register('profiles', ProfileView, 'profile-view')
router.register('files', FileView, 'file-view')
router.register("topics", TopicView, "topic-view")

router.register('tasks', TasksView, 'tasks-view')
router.register('jobs', JobView, 'job-view')
router.register('reports', ReportView, 'report-view')
router.register('identities', IdentityView, "identity-view")
# objects
router.register("objects", graph_reads.StixifyObjectsView, "object-view-orig")
router.register('objects/smos', graph_reads.StixifySMOView, "object-view-smo")
router.register('objects/scos', graph_reads.StixifySCOView, "object-view-sco")
router.register('objects/sros', graph_reads.StixifySROView, "object-view-sro")
router.register('objects/sdos', graph_reads.StixifySDOView, "object-view-sdo")
# values
router.register('values/scos', SCOValueView, "values-view-sco")
router.register('values/sdos', SDOValueView, "values-view-sdo")
# statistics
router.register('statistics', statistics.StatisticsView, "statistics-view")
# txt2stix views
router.register('extractors', ExtractorsView, "extractors-view")

healthcheck = routers.SimpleRouter(use_regex_path=False)
healthcheck.register('', HealthCheckView, "service-status-view")

urlpatterns = [
    path("internal/obstracts/import/", ingest),
    path("internal/topics/evidence/", internal_topic_evidence),
    path("internal/report-withdrawal/status/", internal_withdrawal_status),
    path("internal/report-withdrawal/media/", internal_withdrawal_pdf),
    path(f'api/healthcheck/', include(healthcheck.urls)),
    path(f'api/{API_VERSION}/', include(router.urls)),
    path('admin/', admin.site.urls),
    # YOUR PATTERNS
    path('api/schema/', SchemaViewCached.as_view(), name='schema'),
    # Optional UI:
    path('api/schema/swagger-ui/', SpectacularSwaggerView.as_view(url_name='schema'), name='swagger-ui'),
]


urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)
urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
