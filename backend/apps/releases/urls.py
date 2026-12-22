"""
URL configuration for releases
"""
from django.urls import include, path
from rest_framework.routers import DefaultRouter

from backend.apps.releases.views import ReleaseRepoFileView, ReleaseViewSet

router = DefaultRouter()
router.register(r'releases', ReleaseViewSet, basename='release')

urlpatterns = [
    path('releases/<int:pk>/repo/<path:subpath>', ReleaseRepoFileView.as_view(), name='release-repo-file'),
    path('', include(router.urls)),
]
