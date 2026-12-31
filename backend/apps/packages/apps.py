"""
Packages app configuration
"""
from django.apps import AppConfig


class PackagesConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'backend.apps.packages'
    verbose_name = 'Packages'

    def ready(self):
        # list_cache must register first so caches are cleared before clients are told.
        from backend.apps.packages import list_cache  # noqa: F401
        from backend.apps.packages import realtime  # noqa: F401
