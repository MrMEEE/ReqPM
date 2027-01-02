"""
Release models: build an application from git into RPMs plus a repository
"""
import re
import uuid

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from backend.apps.projects.models import Project


RELEASE_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9._+-]*$')
ACTIVE_BUILD_STATUSES = ('pending', 'building', 'fixing', 'waiting_for_deps')


def rpm_version_from_ref(value: str) -> str:
    """Turn a git ref / tag such as ``v24.6.1`` into a valid RPM Version."""
    value = (value or '').strip()
    if re.match(r'^[vV]\d', value):
        value = value[1:]
    value = re.sub(r'[^A-Za-z0-9._+~^]', '_', value)
    return value or '0'


class Release(models.Model):
    """An application (e.g. AWX) built from source against a dependency project."""

    class Status(models.TextChoices):
        DRAFT = 'draft', _('Draft')
        PREPARING = 'preparing', _('Preparing sources')
        BUILDING = 'building', _('Building')
        COMPLETED = 'completed', _('Completed')
        FAILED = 'failed', _('Failed')

    name = models.CharField(
        max_length=255, unique=True,
        help_text=_('RPM name of the release (lowercase, e.g. "awx")'),
    )
    description = models.TextField(blank=True)
    project = models.ForeignKey(
        Project, on_delete=models.CASCADE, related_name='releases',
        help_text=_('Project whose packages provide build and runtime dependencies'),
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='releases',
    )

    git_url = models.CharField(max_length=500)
    git_ref = models.CharField(
        max_length=255, blank=True,
        help_text=_('Tag, branch or commit to build (defaults to the version)'),
    )
    version = models.CharField(max_length=100, help_text=_('RPM Version of the release'))

    TEMPLATE_PYTHON = 'python'

    spec_template = models.CharField(
        max_length=100, blank=True, default='',
        help_text=_('Template of the release resources (reqpm.yaml), or "python" for the '
                    'generic Python application'),
    )
    template_parameters = models.JSONField(
        default=dict, blank=True,
        help_text=_('Values for the parameters of the selected template'),
    )

    spec_repo_url = models.CharField(
        max_length=500, blank=True,
        verbose_name=_('Release resources'),
        help_text=_('Optional git repository containing the spec, logos, configs and other build resources'),
    )
    spec_repo_ref = models.CharField(max_length=255, blank=True)
    git_credential = models.ForeignKey(
        'core.Credential', on_delete=models.SET_NULL, null=True, blank=True, related_name='releases',
    )
    spec_repo_credential = models.ForeignKey(
        'core.Credential', on_delete=models.SET_NULL, null=True, blank=True, related_name='resource_releases',
    )
    spec_path = models.CharField(
        max_length=500, blank=True,
        help_text=_('Path of the spec inside the spec repository (defaults to the first *.spec)'),
    )

    enable_network = models.BooleanField(
        default=False,
        help_text=_('Allow network access inside mock while building this release'),
    )
    public_repo = models.BooleanField(
        default=False,
        help_text=_('Serve the repository files without authentication (for dnf clients)'),
    )

    package = models.OneToOneField(
        'packages.Package', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='owning_release',
    )

    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    status_message = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'releases'
        ordering = ['name']

    def __str__(self):
        return f"{self.name} {self.version}"

    @property
    def effective_git_ref(self) -> str:
        return self.git_ref or self.version

    @property
    def latest_build(self):
        return self.builds.order_by('-created_at').first()


class ReleaseBuild(models.Model):
    """One build attempt of a release version (kept as history)."""

    class Status(models.TextChoices):
        PREPARING = 'preparing', _('Preparing sources')
        BUILDING = 'building', _('Building')
        COMPLETED = 'completed', _('Completed')
        FAILED = 'failed', _('Failed')
        CANCELLED = 'cancelled', _('Cancelled')

    release = models.ForeignKey(Release, on_delete=models.CASCADE, related_name='builds')
    version = models.CharField(max_length=100)
    git_ref = models.CharField(max_length=255, blank=True)
    git_commit = models.CharField(max_length=64, blank=True)
    details = models.JSONField(
        default=dict, blank=True, help_text=_('Extra information reported by the template'),
    )
    template = models.JSONField(
        null=True, blank=True, help_text=_('Release resources template used by this build'),
    )
    spec_revision = models.ForeignKey(
        'packages.SpecFileRevision', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='release_builds',
    )
    rhel_version = models.CharField(max_length=10, blank=True)

    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PREPARING)
    status_message = models.TextField(blank=True)

    rpm_files = models.JSONField(default=list, blank=True)
    srpm_file = models.CharField(max_length=500, blank=True)
    repo_path = models.CharField(max_length=500, blank=True)
    repo_package_count = models.IntegerField(default=0)
    unmet_requires = models.JSONField(default=list, blank=True)

    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'release_builds'
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.release.name} {self.version} ({self.status})"


class ReleaseTest(models.Model):
    class Status(models.TextChoices):
        QUEUED = 'queued', _('Queued')
        PROVISIONING = 'provisioning', _('Starting VM')
        INSTALLING = 'installing', _('Installing packages')
        CHECKING = 'checking', _('Checking services')
        READY = 'ready', _('Ready for manual testing')
        FAILED = 'failed', _('Test failed')
        STOPPING = 'stopping', _('Removing VM')
        STOPPED = 'stopped', _('Stopped')

    release = models.ForeignKey(Release, on_delete=models.CASCADE, related_name='tests')
    build = models.ForeignKey(ReleaseBuild, on_delete=models.CASCADE, related_name='tests')
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    slot = models.PositiveSmallIntegerField(default=1, editable=False, null=True, unique=True)
    active = models.BooleanField(default=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.QUEUED)
    status_message = models.TextField(blank=True)
    log = models.TextField(blank=True)
    guest_ip = models.GenericIPAddressField(null=True, blank=True)
    web_port = models.PositiveIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            models.CheckConstraint(
                check=(models.Q(active=True, slot__isnull=False, slot=1)
                       | models.Q(active=False, slot__isnull=True)),
                name='release_test_active_slot',
            ),
        ]

    @property
    def resource_name(self):
        return f'reqpm-test-{self.token.hex[:12]}'

    @property
    def route_host(self):
        """The host name OpenShift gives the test's route: <route>-<namespace>.<domain>."""
        namespace = settings.REQPM['RELEASE_TEST_NAMESPACE']
        domain = settings.REQPM['RELEASE_TEST_ROUTE_DOMAIN']
        return f'{self.resource_name}-{namespace}.{domain}' if namespace and domain else ''
