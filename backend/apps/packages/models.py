"""
Package models for RPM package management
"""
from django.db import models
from django.conf import settings
from django.utils.translation import gettext_lazy as _
from backend.apps.projects.models import Project


class PackageQuerySet(models.QuerySet):
    def exclude_releases(self):
        """Project dependency packages only (hide packages backing a Release)."""
        return self.exclude(package_type='release')

    def update(self, **kwargs):
        """Notify clients, as update() and bulk_update() send no model signals."""
        from backend.apps.packages.realtime import is_state_change, packages_changed

        if not is_state_change(kwargs):
            return super().update(**kwargs)
        rows = list(self.values_list('pk', 'project_id'))
        updated = super().update(**kwargs)
        if updated:
            packages_changed(rows, using=self.db)
        return updated


class Package(models.Model):
    """
    Represents an RPM package (from requirements or main project)
    """
    class PackageType(models.TextChoices):
        DEPENDENCY = 'dependency', _('Dependency')
        MAIN = 'main', _('Main Project')
        EXTRA = 'extra', _('Extra Package')
        RELEASE = 'release', _('Release')
    
    class Status(models.TextChoices):
        PENDING = 'pending', _('Pending')
        ANALYZING = 'analyzing', _('Analyzing Dependencies')
        READY = 'ready', _('Ready to Build')
        BUILDING = 'building', _('Building')
        BUILT = 'built', _('Built')
        FAILED = 'failed', _('Failed')
        SKIPPED = 'skipped', _('Skipped')

    class BuildSystem(models.TextChoices):
        UNKNOWN = 'unknown', _('Unknown')
        SETUPTOOLS = 'setuptools', _('Setuptools (setup.py)')
        POETRY = 'poetry', _('Poetry Core')
        FLIT = 'flit', _('Flit Core')
        HATCHLING = 'hatchling', _('Hatchling')
        PDM = 'pdm', _('PDM Backend')
        MESON = 'meson', _('Meson Python')
        SCIKIT_BUILD = 'scikit-build', _('Scikit-Build Core')
        OTHER_PYPROJECT = 'other-pyproject', _('Other (pyproject.toml)')
    
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name='packages'
    )
    
    # Package information
    name = models.CharField(max_length=255)
    python_name = models.CharField(
        max_length=255,
        blank=True,
        default='',
        help_text=_('Original Python package name from PyPI')
    )
    version = models.CharField(max_length=100)
    release = models.CharField(max_length=50, default='1')
    
    # Package metadata
    package_type = models.CharField(
        max_length=20,
        choices=PackageType.choices,
        default=PackageType.DEPENDENCY
    )
    summary = models.CharField(max_length=500, blank=True)
    description = models.TextField(blank=True)
    homepage = models.URLField(max_length=500, blank=True)
    license = models.CharField(max_length=100, blank=True)
    
    # Build requirements from requirements.txt
    requirement_spec = models.CharField(
        max_length=255,
        blank=True,
        help_text=_('Original requirement specification, e.g., "package>=1.0,<2.0"')
    )
    requirements_file = models.CharField(
        max_length=500,
        blank=True,
        help_text=_('Requirements file this package was defined in (for direct dependencies)')
    )
    is_direct_dependency = models.BooleanField(
        default=False,
        help_text=_('True if package is directly listed in requirements files, False if indirect dependency')
    )
    cleanup_keep = models.BooleanField(default=False)
    cleanup_candidate = models.BooleanField(default=False)
    direct_requirements = models.JSONField(default=list, blank=True)
    distribution_providers = models.JSONField(default=list, blank=True)
    distribution_checked_at = models.DateTimeField(null=True, blank=True)
    distribution_error = models.TextField(blank=True)
    distribution_config = models.JSONField(default=dict, blank=True)
    distribution_input_hash = models.CharField(max_length=64, blank=True)
    distribution_selection = models.JSONField(default=dict, blank=True)
    distribution_update_available = models.BooleanField(default=False, db_default=False, db_index=True)
    distribution_auto_select_pending = models.BooleanField(default=False)
    git_requirement = models.TextField(
        blank=True,
        help_text=_('Git source URL, requested ref and optional source subdirectory'),
    )
    git_commit = models.CharField(max_length=40, blank=True)
    git_archive_sha256 = models.CharField(max_length=64, blank=True)
    git_python_version = models.CharField(max_length=100, blank=True)
    git_metadata = models.JSONField(default=dict, blank=True)
    requested_extras = models.JSONField(default=list, blank=True)
    source_cache_isolated = models.BooleanField(default=False, db_default=False)
    source_cache_generation = models.CharField(max_length=32, blank=True, default='', db_default='')
    source_update_spec_pending = models.BooleanField(default=False, db_default=False)
    build_target = models.CharField(max_length=32, default='auto')
    
    # Status
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING
    )
    status_message = models.TextField(blank=True)
    
    # Deprecated - keeping for backward compatibility during migration
    build_order = models.IntegerField(
        default=0,
        blank=True,
        null=True,
        help_text=_('DEPRECATED: Build order no longer used, builds happen on-demand')
    )
    
    # Spec file information
    spec_file_content = models.TextField(blank=True)
    spec_file_path = models.CharField(max_length=500, blank=True)
    spec_file_modified = models.BooleanField(default=False)
    autofix_enabled = models.BooleanField(
        default=True,
        help_text=_('Automatically apply rule-based and AI fixes when a build fails'),
    )
    
    # Build information (stored directly on package)
    build_status = models.CharField(
        max_length=20,
        choices=[
            ('not_built', 'Not Built'),
            ('waiting_for_deps', 'Waiting for Dependencies'),
            ('dep_build_pending', 'Dependency Build Pending'),
            ('pending', 'Pending'),
            ('building', 'Building'),
            ('fixing', 'Fixing'),
            ('completed', 'Completed'),
            ('not_required', 'Provided by distribution'),
            ('failed', 'Failed'),
            ('missing_packages', 'Missing Packages'),
        ],
        default='not_built',
        help_text=_('Current build status for this package')
    )
    build_started_at = models.DateTimeField(null=True, blank=True)
    build_completed_at = models.DateTimeField(null=True, blank=True)
    build_log = models.TextField(blank=True)
    build_root_log = models.TextField(blank=True)
    build_state_log = models.TextField(blank=True)
    last_build_log = models.TextField(blank=True)
    last_build_root_log = models.TextField(blank=True)
    last_build_state_log = models.TextField(blank=True)
    build_error_message = models.TextField(blank=True)
    autofix_context = models.JSONField(default=dict, blank=True)
    build_dependency_repo_url = models.CharField(
        max_length=500,
        blank=True,
        default='',
        help_text=_('Local dependency repo URL used for this build (project-scoped)')
    )
    analyzed_errors = models.JSONField(default=list, blank=True, help_text=_('Parsed build error analysis'))
    build_system = models.CharField(
        max_length=30,
        choices=BuildSystem.choices,
        default=BuildSystem.UNKNOWN,
        blank=True,
        help_text=_('Build system used by this package (auto-detected or manually set)')
    )
    srpm_path = models.CharField(max_length=500, blank=True, null=True)
    rpm_path = models.CharField(max_length=500, blank=True, null=True)
    rpm_metadata = models.JSONField(default=list, blank=True)
    rpm_metadata_error = models.TextField(blank=True)
    # A database default and a nullable column let workers still running older code add packages.
    build_number = models.PositiveIntegerField(
        default=0, db_default=0,
        help_text=_('Number of the last successful build; it is the release of the built RPMs'),
    )
    retained_builds = models.JSONField(
        default=list, blank=True, null=True,
        help_text=_('The successful builds, newest first, whose RPMs stay in the repositories'),
    )
    
    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_built_at = models.DateTimeField(null=True, blank=True)
    sources_fetched_at = models.DateTimeField(
        null=True, blank=True,
        help_text=_('When sources were last successfully fetched')
    )

    objects = PackageQuerySet.as_manager()

    @property
    def is_release(self) -> bool:
        return self.package_type == self.PackageType.RELEASE

    def archive_build_logs(self) -> None:
        """Move the current attempt logs to the last-attempt fields and clear them."""
        if self.build_log or self.build_root_log or self.build_state_log:
            self.last_build_log = self.build_log
            self.last_build_root_log = self.build_root_log
            self.last_build_state_log = self.build_state_log
        self.build_log = ''
        self.build_root_log = ''
        self.build_state_log = ''
    
    class Meta:
        db_table = 'packages'
        unique_together = ['project', 'name', 'version']
        ordering = ['name']
        indexes = [
            models.Index(fields=['project', 'status']),
            models.Index(fields=['status']),
            models.Index(fields=['package_type']),
            models.Index(fields=['project', 'build_status']),
            models.Index(fields=['build_status']),
        ]
    
    def __str__(self):
        return f"{self.name}-{self.version}"
    
    @property
    def enabled_extras(self):
        """Get list of enabled extras for this package"""
        return list(self.extras.filter(enabled=True).values_list('name', flat=True))
    
    @property
    def nvr(self):
        """Get Name-Version-Release string"""
        return f"{self.name}-{self.version}-{self.release}"
    
    @property
    def source_fetched(self):
        """Check if source file has been downloaded."""
        return not self.source_update_spec_pending and self._existing_source_path() is not None

    def _existing_source_path(self):
        from pathlib import Path
        from backend.core.source_archives import is_source_archive

        if self.git_requirement:
            if not self.git_commit:
                return None
            source = self.source_directory / f'{self.name}-{self.git_commit}.tar.gz'
            try:
                return source if source.is_file() and source.stat().st_size else None
            except FileNotFoundError:
                return None
        sources_dir = self.source_directory
        if not sources_dir.exists():
            return None
        for f in sources_dir.iterdir():
            if not is_source_archive(f.name) or not f.is_file():
                continue
            try:
                if f.stat().st_size > 0:
                    return f
            except FileNotFoundError:
                continue
        return None
    
    @property
    def source_path(self):
        """Get the path to the source file"""
        source = self._existing_source_path()
        if source is not None:
            return str(source)
        filename = (
            f'{self.name}-{self.git_commit}.tar.gz'
            if self.git_requirement and self.git_commit else f'{self.name}-{self.version}.tar.gz'
        )
        return str(self.source_directory / filename)

    @property
    def source_directory(self):
        import hashlib
        from pathlib import Path

        root = Path(settings.REQPM['BUILD_DIR'])
        if self.git_requirement:
            return root / 'git_sources' / str(self.project_id) / str(self.pk)
        if self.source_cache_isolated and not self.is_release:
            version_key = hashlib.sha256(self.version.encode()).hexdigest()
            return root / 'package_sources' / str(self.project_id) / str(self.pk) / version_key / self.source_cache_generation
        return root / 'sources' / self.name


class PackageDependency(models.Model):
    """
    Tracks dependencies between packages
    """
    class DependencyType(models.TextChoices):
        BUILD = 'build', _('Build Dependency')
        RUNTIME = 'runtime', _('Runtime Dependency')
        BOTH = 'both', _('Build and Runtime')
    
    package = models.ForeignKey(
        Package,
        on_delete=models.CASCADE,
        related_name='dependencies'
    )
    depends_on = models.ForeignKey(
        Package,
        on_delete=models.CASCADE,
        related_name='dependents'
    )
    dependency_type = models.CharField(
        max_length=20,
        choices=DependencyType.choices,
        default=DependencyType.BUILD
    )
    
    # Optional version constraints
    version_constraint = models.CharField(
        max_length=255,
        blank=True,
        help_text=_('Version constraint, e.g., ">= 1.0"')
    )
    
    class Meta:
        db_table = 'package_dependencies'
        unique_together = ['package', 'depends_on']
        verbose_name_plural = 'Package dependencies'
    
    def __str__(self):
        return f"{self.package.name} -> {self.depends_on.name}"


class GitBuildSource(models.Model):
    """Source provenance for one attempted Git-backed package build."""
    package = models.ForeignKey(Package, on_delete=models.CASCADE, related_name='git_build_sources')
    requirement = models.TextField()
    commit = models.CharField(max_length=40)
    archive_sha256 = models.CharField(max_length=64)
    python_version = models.CharField(max_length=100)
    started_at = models.DateTimeField()

    class Meta:
        db_table = 'git_build_sources'
        ordering = ['-started_at']


class PackageBuild(models.Model):
    """
    Represents a build of a package for a specific RHEL version/arch
    """
    class Status(models.TextChoices):
        PENDING = 'pending', _('Pending')
        SCHEDULED = 'scheduled', _('Scheduled')
        BUILDING = 'building', _('Building')
        COMPLETED = 'completed', _('Completed')
        FAILED = 'failed', _('Failed')
    
    package = models.ForeignKey(
        Package,
        on_delete=models.CASCADE,
        related_name='builds'
    )
    
    # Build target
    rhel_version = models.CharField(max_length=20)
    architecture = models.CharField(max_length=20, default='x86_64')
    
    # Build information
    mock_config = models.CharField(max_length=255)
    build_log = models.TextField(blank=True)
    build_log_path = models.CharField(max_length=500, blank=True)
    
    # Build artifacts
    srpm_path = models.CharField(max_length=500, blank=True)
    rpm_paths = models.JSONField(
        default=list,
        help_text=_('List of paths to built RPM files')
    )
    
    # Status
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING
    )
    error_message = models.TextField(blank=True)
    
    # Build metadata
    build_duration = models.IntegerField(
        null=True,
        blank=True,
        help_text=_('Build duration in seconds')
    )
    builder_host = models.CharField(max_length=255, blank=True)
    
    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    
    class Meta:
        db_table = 'package_builds'
        unique_together = ['package', 'rhel_version', 'architecture']
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['package', 'status']),
            models.Index(fields=['status']),
            models.Index(fields=['rhel_version']),
        ]
    
    def __str__(self):
        return f"{self.package.nvr} (RHEL {self.rhel_version}/{self.architecture})"


class SpecFileRevision(models.Model):
    """
    Tracks revisions of spec files for version control
    """
    package = models.ForeignKey(
        Package,
        on_delete=models.CASCADE,
        related_name='spec_revisions'
    )
    
    content = models.TextField()
    commit_message = models.TextField()

    # Context stored when an AI fix is applied — used to retrieve similar past
    # fixes as few-shot examples for future LLM calls.
    # Schema: {"error_keywords": [...], "error_excerpt": "...", "actions": [...]}
    fix_context = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text="Error fingerprint + actions stored for AI few-shot retrieval"
    )

    class AIFeedback(models.TextChoices):
        UNKNOWN = 'unknown', _('Unknown')
        CORRECT = 'correct', _('Correct')
        WRONG = 'wrong', _('Wrong')

    ai_feedback = models.CharField(
        max_length=20,
        choices=AIFeedback.choices,
        default=AIFeedback.UNKNOWN,
        help_text='User feedback for AI-generated fix quality'
    )
    ai_feedback_note = models.TextField(blank=True)
    ai_feedback_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ai_fix_feedbacks'
    )
    ai_feedback_at = models.DateTimeField(null=True, blank=True)

    ai_taught = models.BooleanField(
        default=False,
        help_text='Whether this revision was explicitly marked as a learning example for AI'
    )
    ai_taught_note = models.TextField(blank=True)
    ai_taught_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ai_taught_revisions'
    )
    ai_taught_at = models.DateTimeField(null=True, blank=True)

    # Git information (if pushed to spec repo)
    git_commit_hash = models.CharField(max_length=40, blank=True)
    git_commit_url = models.URLField(max_length=500, blank=True)
    
    # Author
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='spec_revisions'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table = 'spec_file_revisions'
        ordering = ['-created_at']
    
    def __str__(self):
        return f"{self.package.name} spec revision at {self.created_at}"


class AIFixAttempt(models.Model):
    """
    One exchange with the AI fixer: the prompt sent, the raw model response,
    the parsed outcome and (if applied) the resulting spec revision. Replies
    from users are chained via ``parent`` so the conversation can be resumed.
    """
    class Source(models.TextChoices):
        AUTOFIX = 'autofix', _('Autofix')
        USER_REPLY = 'user_reply', _('User reply')

    class Status(models.TextChoices):
        PENDING = 'pending', _('Pending')
        RUNNING = 'running', _('Running')
        APPLIED = 'applied', _('Applied')
        NO_FIX = 'no_fix', _('No fix proposed')
        INVALID_RESPONSE = 'invalid_response', _('Invalid response')
        VALIDATION_FAILED = 'validation_failed', _('Validation failed')
        UNCHANGED = 'unchanged', _('Spec unchanged')
        ERROR = 'error', _('Error')

    package = models.ForeignKey(Package, on_delete=models.CASCADE, related_name='ai_attempts')
    parent = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True, related_name='replies'
    )
    source = models.CharField(max_length=20, choices=Source.choices, default=Source.AUTOFIX)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)

    user_message = models.TextField(blank=True)
    prompt = models.TextField(blank=True)
    raw_response = models.TextField(blank=True)
    error_category = models.CharField(max_length=200, blank=True)
    reasoning = models.TextField(blank=True)
    actions = models.JSONField(default=list, blank=True)
    applied_changes = models.JSONField(default=list, blank=True)
    error_message = models.TextField(blank=True)
    model_name = models.CharField(max_length=200, blank=True)
    rebuild_requested = models.BooleanField(default=False)

    revision = models.ForeignKey(
        SpecFileRevision, on_delete=models.SET_NULL, null=True, blank=True, related_name='ai_attempts'
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='ai_fix_attempts'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'ai_fix_attempts'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['package', 'created_at'])]

    def __str__(self):
        return f"AI attempt {self.id} for {self.package.name} ({self.status})"


class PackageLog(models.Model):
    """
    Stores log messages for package operations
    """
    class Level(models.TextChoices):
        DEBUG = 'debug', _('Debug')
        INFO = 'info', _('Info')
        WARNING = 'warning', _('Warning')
        ERROR = 'error', _('Error')
    
    package = models.ForeignKey(
        Package,
        on_delete=models.CASCADE,
        related_name='logs'
    )
    level = models.CharField(
        max_length=10,
        choices=Level.choices,
        default=Level.INFO
    )
    message = models.TextField()
    timestamp = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        db_table = 'package_logs'
        ordering = ['timestamp']
        indexes = [
            models.Index(fields=['package', 'timestamp']),
            models.Index(fields=['package', 'level']),
        ]


class PackageExtra(models.Model):
    """
    Represents an optional 'extra' feature for a Python package
    (e.g., requests[security], requests[socks])
    """
    package = models.ForeignKey(
        Package,
        on_delete=models.CASCADE,
        related_name='extras'
    )
    name = models.CharField(
        max_length=100,
        help_text=_('Name of the extra feature (e.g., security, socks)')
    )
    enabled = models.BooleanField(
        default=False,
        help_text=_('Whether this extra should be included in the spec file')
    )
    dependencies = models.TextField(
        blank=True,
        help_text=_('Comma-separated list of dependencies for this extra')
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'package_extras'
        unique_together = ['package', 'name']
        ordering = ['name']
        indexes = [
            models.Index(fields=['package', 'enabled']),
        ]
    
    def __str__(self):
        return f"{self.package.name}[{self.name}]"
    
    def __str__(self):
        return f"[{self.level}] {self.package.name}: {self.message[:50]}"
