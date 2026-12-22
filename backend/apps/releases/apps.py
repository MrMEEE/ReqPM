"""
Releases app configuration
"""
from django.apps import AppConfig


class ReleasesConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'backend.apps.releases'
    verbose_name = 'Releases'
