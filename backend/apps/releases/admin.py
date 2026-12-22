from django.contrib import admin

from backend.apps.releases.models import Release, ReleaseBuild


@admin.register(Release)
class ReleaseAdmin(admin.ModelAdmin):
    list_display = ('name', 'project', 'version', 'status', 'updated_at')
    list_filter = ('status',)
    search_fields = ('name', 'git_url')


@admin.register(ReleaseBuild)
class ReleaseBuildAdmin(admin.ModelAdmin):
    list_display = ('release', 'version', 'rhel_version', 'status', 'created_at')
    list_filter = ('status',)
