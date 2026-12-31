"""
Builds URL configuration
"""
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from backend.apps.builds.views import (
    BuildJobViewSet, BuildQueueViewSet, BuildWorkerViewSet, RemoteBuilderViewSet,
    available_targets,
)
from backend.apps.builds import agent_api
from backend.apps.builds.health import system_health

router = DefaultRouter()
router.register(r'build-jobs', BuildJobViewSet, basename='buildjob')
router.register(r'build-queue', BuildQueueViewSet, basename='buildqueue')
router.register(r'build-workers', BuildWorkerViewSet, basename='buildworker')
router.register(r'builders', RemoteBuilderViewSet, basename='remotebuilder')

agent_urls = [
    path('poll/', agent_api.poll),
    path('builds/<int:build_id>/registry-token/', agent_api.registry_token),
    path('builds/<int:build_id>/files/', agent_api.files),
    path('builds/<int:build_id>/srpm/', agent_api.srpm),
    path('builds/<int:build_id>/repo/', agent_api.repo_file),
    path('builds/<int:build_id>/logs/<str:name>/', agent_api.build_log),
    path('builds/<int:build_id>/output/<str:name>/', agent_api.output_file),
    path('builds/<int:build_id>/result/', agent_api.build_result),
]

urlpatterns = [
    path('', include(router.urls)),
    path('builder-agent/', include(agent_urls)),
    path('available-targets/', available_targets, name='available-targets'),
    path('system-health/', system_health, name='system-health'),
]
