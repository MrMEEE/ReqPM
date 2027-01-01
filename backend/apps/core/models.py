"""
System settings model
"""
from django.conf import settings
from django.db import models
from django.core.validators import MinValueValidator, MaxValueValidator
from django.core.cache import cache


class SystemSettings(models.Model):
    """
    System-wide settings for ReqPM
    
    Singleton model - only one instance should exist
    """
    
    # Build settings
    max_concurrent_builds = models.IntegerField(
        default=4,
        validators=[MinValueValidator(1), MaxValueValidator(20)],
        help_text="Maximum number of simultaneous builds (1-20)"
    )

    celery_worker_concurrency = models.IntegerField(
        default=4,
        validators=[MinValueValidator(1), MaxValueValidator(20)],
        help_text="Number of Celery worker processes for the main task queue"
    )

    celery_ai_concurrency = models.IntegerField(
        default=2,
        validators=[MinValueValidator(1), MaxValueValidator(20)],
        help_text="Number of dedicated AI-fix worker processes (restart workers to apply)"
    )

    mock_memory_limit = models.CharField(
        max_length=20,
        blank=True,
        default='',
        help_text="Per-build memory cap enforced via cgroup (e.g. 8G, 4096M). Leave empty to disable."
    )
    
    # Cleanup settings
    cleanup_builds_after_days = models.IntegerField(
        default=30,
        validators=[MinValueValidator(1), MaxValueValidator(365)],
        help_text="Remove build artifacts older than N days"
    )
    
    cleanup_repos_after_days = models.IntegerField(
        default=7,
        validators=[MinValueValidator(1), MaxValueValidator(90)],
        help_text="Remove old git repository clones after N days"
    )
    
    # Sync settings
    auto_sync_projects = models.BooleanField(
        default=True,
        help_text="Automatically sync projects from git repositories"
    )
    
    sync_interval_hours = models.IntegerField(
        default=6,
        validators=[MinValueValidator(1), MaxValueValidator(24)],
        help_text="Hours between automatic project syncs"
    )
    
    # Repository settings
    repository_sync_interval_minutes = models.IntegerField(
        default=30,
        validators=[MinValueValidator(5), MaxValueValidator(1440)],
        help_text="Minutes between repository metadata syncs"
    )
    
    # AI fixer settings
    AI_BACKEND_CHOICES = [
        ('builtin', 'Built-in (llama.cpp, no external services)'),
        ('ollama', 'Ollama'),
        ('openai', 'OpenAI-compatible API'),
    ]
    
    ai_fixer_enabled = models.BooleanField(
        default=False,
        help_text="Use an LLM as fallback when rule-based build fixers fail"
    )
    
    ai_fixer_backend = models.CharField(
        max_length=20,
        choices=AI_BACKEND_CHOICES,
        default='builtin',
        help_text="LLM backend to use"
    )
    
    ai_fixer_model = models.CharField(
        max_length=200,
        default='qwen2.5-coder-3b',
        help_text="Model key (builtin) or model name (ollama/openai)"
    )
    
    ai_fixer_base_url = models.CharField(
        max_length=500,
        default='http://localhost:11434',
        blank=True,
        help_text="Base URL for ollama/openai backends"
    )
    
    ai_fixer_api_key = models.CharField(
        max_length=500,
        blank=True,
        default='',
        help_text="API key for OpenAI-compatible backends"
    )
    
    ai_fixer_timeout = models.IntegerField(
        default=300,
        validators=[MinValueValidator(30), MaxValueValidator(1800)],
        help_text="LLM request timeout in seconds"
    )

    ai_fixer_slot_wait_timeout = models.IntegerField(
        default=45,
        validators=[MinValueValidator(5), MaxValueValidator(3600)],
        help_text="Seconds to wait for an available AI fixer slot before failing"
    )

    ai_fixer_max_attempts = models.IntegerField(
        default=3,
        validators=[MinValueValidator(1), MaxValueValidator(10)],
        help_text="Maximum number of AI fix attempts per package before giving up"
    )

    ai_fixer_max_concurrent = models.IntegerField(
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(10)],
        help_text="Maximum number of packages the AI fixer may work on simultaneously"
    )

    ai_fixer_allow_insert_lines = models.BooleanField(
        default=False,
        help_text="Allow the AI fixer to insert arbitrary lines next to an exact spec line"
    )

    ai_fixer_allow_spec_rewrite = models.BooleanField(
        default=False,
        help_text="Allow the AI fixer to replace the complete spec file"
    )
    
    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name = "System Settings"
        verbose_name_plural = "System Settings"
    
    def __str__(self):
        return "System Settings"
    
    def save(self, *args, **kwargs):
        """Ensure singleton pattern"""
        self.pk = 1
        super().save(*args, **kwargs)
        # Clear cache when settings change
        cache.delete('system_settings')
    
    def delete(self, *args, **kwargs):
        """Prevent deletion"""
        pass
    
    @classmethod
    def load(cls):
        """Load settings (singleton)"""
        settings = cache.get('system_settings')
        if settings is None:
            settings, created = cls.objects.get_or_create(pk=1)
            cache.set('system_settings', settings, timeout=300)  # Cache for 5 minutes
        return settings


class AIKnowledgeEntry(models.Model):
    """
    Portable AI fixer learning example.

    Unlike SpecFileRevision learning data, entries are not tied to a local
    package, so they can be exported from one ReqPM instance and imported
    into another.
    """

    class Feedback(models.TextChoices):
        UNKNOWN = 'unknown', 'Unknown'
        CORRECT = 'correct', 'Correct'
        WRONG = 'wrong', 'Wrong'

    fingerprint = models.CharField(max_length=64, unique=True)
    package_name = models.CharField(max_length=255, blank=True)
    error_excerpt = models.TextField(blank=True)
    error_keywords = models.JSONField(default=list, blank=True)
    actions = models.JSONField(default=list, blank=True)
    description = models.TextField(blank=True)
    feedback = models.CharField(max_length=20, choices=Feedback.choices, default=Feedback.UNKNOWN)
    note = models.TextField(blank=True)
    taught = models.BooleanField(default=False)
    success_after_fix = models.BooleanField(default=False)
    source = models.CharField(max_length=255, blank=True, help_text='Where this entry was imported from')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'ai_knowledge_entries'
        ordering = ['-updated_at']

    def __str__(self):
        return f'{self.package_name or "?"}: {self.description[:60]}'


class Credential(models.Model):
    """A user's SSH key or API token for Git access. The secret is encrypted."""

    class Type(models.TextChoices):
        SSH = 'ssh', 'SSH key'
        TOKEN = 'token', 'API token'

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='credentials')
    name = models.CharField(max_length=100)
    type = models.CharField(max_length=10, choices=Type.choices)
    secret = models.TextField()
    public_key = models.TextField(blank=True)
    username = models.CharField(max_length=255, blank=True)
    host = models.CharField(max_length=255, blank=True, help_text='The only host an API token is sent to')
    known_hosts = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'credentials'
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['owner', 'name'], name='unique_credential_name')]

    def __str__(self):
        return self.name
