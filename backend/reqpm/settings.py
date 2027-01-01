"""
Django settings for ReqPM project.
"""

import os
from pathlib import Path
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# Build paths inside the project
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.getenv('SECRET_KEY', 'django-insecure-change-this-in-production')

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.getenv('DEBUG', 'False') == 'True'

ALLOWED_HOSTS = os.getenv('ALLOWED_HOSTS', 'localhost,127.0.0.1').split(',')
if os.getenv('TRUST_PROXY_HTTPS', 'false').lower() in ('true', '1', 'yes'):
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
CSRF_TRUSTED_ORIGINS = list(filter(None, os.getenv('CSRF_TRUSTED_ORIGINS', '').split(',')))

# Application definition
INSTALLED_APPS = [
    'daphne',  # Must be first for channels
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    
    # Third party apps
    'rest_framework',
    'rest_framework_simplejwt',
    'django_filters',
    'corsheaders',
    'drf_spectacular',
    'django_celery_beat',
    'django_celery_results',
    'guardian',
    'channels',
    
    # ReqPM apps
    'backend.apps.core',
    'backend.apps.users',
    'backend.apps.projects',
    'backend.apps.packages',
    'backend.apps.builds',
    'backend.apps.repositories',
    'backend.apps.releases',
    'backend.apps.tasks',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'backend.reqpm.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'backend' / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'backend.reqpm.wsgi.application'
ASGI_APPLICATION = 'backend.reqpm.asgi.application'

# Channels configuration
CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels_redis.core.RedisChannelLayer',
        'CONFIG': {
            "hosts": [os.getenv('VALKEY_CHANNEL_URL') or os.getenv('REDIS_CHANNEL_URL') or (
                os.getenv('REDIS_HOST', 'localhost'), int(os.getenv('REDIS_PORT', 6379))
            )],
        },
    },
}

# Database configuration
DB_ENGINE = os.getenv('DB_ENGINE', 'sqlite')

if DB_ENGINE == 'mysql':
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.mysql',
            'NAME': os.getenv('DB_NAME', 'reqpm'),
            'USER': os.getenv('DB_USER', 'reqpm'),
            'PASSWORD': os.getenv('DB_PASSWORD', 'reqpm'),
            'HOST': os.getenv('DB_HOST', 'localhost'),
            'PORT': os.getenv('DB_PORT', '3306'),
            'OPTIONS': {
                'charset': 'utf8mb4',
                'init_command': "SET sql_mode='STRICT_TRANS_TABLES'",
            },
        }
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
            'OPTIONS': {
                # Wait up to 30 s for a write lock instead of immediately raising
                # "database is locked" when multiple Celery workers write concurrently.
                'timeout': 30,
            },
        }
    }

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

# Custom user model
AUTH_USER_MODEL = 'users.User'

# Internationalization
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

# Static files (CSS, JavaScript, Images)
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [BASE_DIR / 'backend' / 'static']
STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

# Media files
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# REST Framework settings
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'rest_framework_simplejwt.authentication.JWTAuthentication',
        'rest_framework.authentication.SessionAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 50,
    'DEFAULT_FILTER_BACKENDS': [
        'django_filters.rest_framework.DjangoFilterBackend',
        'rest_framework.filters.SearchFilter',
        'rest_framework.filters.OrderingFilter',
    ],
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
}

# JWT Settings
from datetime import timedelta

SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(hours=1),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
}

# Spectacular settings (API documentation)
SPECTACULAR_SETTINGS = {
    'TITLE': 'ReqPM API',
    'DESCRIPTION': 'Python Requirements to RPM Package Manager',
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
}

# CORS settings
CORS_ALLOWED_ORIGINS = os.getenv(
    'CORS_ALLOWED_ORIGINS', 
    'http://localhost:3000,http://127.0.0.1:3000'
).split(',')

# Cache Configuration (required for django-celery-results)
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.redis.RedisCache',
        'LOCATION': os.getenv('VALKEY_CACHE_URL') or os.getenv('REDIS_CACHE_URL', 'redis://localhost:6379/2'),
    }
}

# Celery Configuration
CELERY_BROKER_URL = os.getenv('CELERY_BROKER_URL', 'redis://localhost:6379/1')
CELERY_RESULT_BACKEND = 'django-db'  # Store results in Django database
CELERY_CACHE_BACKEND = 'django-cache'  # Use Django cache for additional caching
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_IGNORE_RESULT = False  # Store all task results
CELERY_TASK_STORE_ERRORS_EVEN_IF_IGNORED = True  # Store errors even if task ignores results
CELERY_TASK_TIME_LIMIT = 3600  # 1 hour
CELERY_TASK_SOFT_TIME_LIMIT = 3300  # 55 minutes
# Longest a single RPM build may run. Build tasks override the Celery limits
# above with this plus time for the SRPM and result handling.
BUILD_TIMEOUT_SECONDS = int(os.getenv('BUILD_TIMEOUT_SECONDS') or 14400)
BUILD_TASK_SOFT_TIME_LIMIT = BUILD_TIMEOUT_SECONDS + 900
BUILD_TASK_TIME_LIMIT = BUILD_TASK_SOFT_TIME_LIMIT + 300
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_WORKER_MAX_TASKS_PER_CHILD = 1000
CELERY_RESULT_EXTENDED = True  # Store task arguments and more details

# Route project-level tasks to a dedicated queue consumed by a single-concurrency
# worker.  This prevents concurrent resolution runs from fighting over the SQLite
# write lock when multiple projects are created or re-synced at the same time.
CELERY_TASK_ROUTES = {
    'backend.apps.projects.tasks.clone_project_task': {'queue': 'projects'},
    'backend.apps.projects.tasks.resolve_dependencies_task': {'queue': 'projects'},
    'backend.apps.projects.tasks.sync_all_projects_task': {'queue': 'projects'},
    # RPM builds run on the dedicated build worker; everything else (fetching,
    # spec generation, metadata, orchestration) stays on the
    # default queue served by the "tasks" worker so it never waits on builds.
    'backend.apps.packages.tasks.build_single_package_task': {'queue': 'builds'},
    'backend.apps.builds.tasks.build_package_task': {'queue': 'builds'},
    # Model requests have their own processes and never consume RPM build slots.
    'backend.apps.packages.tasks.ai_fix_package_task': {'queue': 'ai'},
    'packages.ai_fixer_reply': {'queue': 'ai'},
    'backend.apps.core.tasks.test_ai_backend_task': {'queue': 'ai'},
}

# Some deployments isolate Mock privileges to a dedicated worker.
if mock_task_queue := os.getenv('MOCK_TASK_QUEUE'):
    for task in (
        'backend.apps.projects.tasks.refresh_distribution_availability_task',
        'backend.apps.projects.tasks.prepare_source_review_task',
        'backend.apps.packages.tasks.prepare_discovered_dependency_task',
        'backend.apps.builds.tasks.cleanup_mock_roots_task',
    ):
        CELERY_TASK_ROUTES[task] = {'queue': mock_task_queue}

# Django Guardian settings
AUTHENTICATION_BACKENDS = (
    'django.contrib.auth.backends.ModelBackend',
    'guardian.backends.ObjectPermissionBackend',
)

# ReqPM specific settings
REQPM = {
    # Build settings
    'MOCK_CONFIG_DIR': os.getenv('MOCK_CONFIG_DIR', '/etc/mock'),
    'BUILD_DIR': os.getenv('BUILD_DIR', str(BASE_DIR / 'build_artifacts')),
    'BUILD_ARTIFACTS_DIR': os.getenv('BUILD_ARTIFACTS_DIR', str(BASE_DIR / 'build_artifacts')),
    'SHARED_WORKSPACE': os.getenv('REQPM_SHARED_WORKSPACE', '').lower() == 'true',
    'AI_KUBERNETES_MANAGED': os.getenv('AI_KUBERNETES_MANAGED', '').lower() == 'true',
    'AI_MODELS_DIR': os.getenv('AI_MODELS_DIR', ''),
    'RETAINED_ARTIFACTS_DIR': os.getenv('RETAINED_ARTIFACTS_DIR', ''),
    'PROJECT_REPOSITORY_DIR': os.getenv('PROJECT_REPOSITORY_DIR', ''),
    'RELEASE_REPOSITORY_DIR': os.getenv('RELEASE_REPOSITORY_DIR', ''),
    'MOCK_CACHE_DIR': os.getenv('MOCK_CACHE_DIR', str(BASE_DIR / 'mock_cache')),
    'REPOSITORY_DIR': os.getenv('REPOSITORY_DIR', str(BASE_DIR / 'repositories')),
    'GIT_CACHE_DIR': os.getenv('GIT_CACHE_DIR', str(BASE_DIR / 'git_cache')),
    
    # Build concurrency
    'MAX_CONCURRENT_BUILDS': int(os.getenv('MAX_CONCURRENT_BUILDS', '4')),
    # Concurrent non-build jobs (source fetch, spec generation); these use their
    # own slots so they are never blocked by running builds.
    'MAX_CONCURRENT_TASKS': int(os.getenv('MAX_CONCURRENT_TASKS', '2')),
    'RELEASE_TEST_BACKEND': os.getenv('RELEASE_TEST_BACKEND', 'libvirt'),
    'RELEASE_TEST_NAMESPACE': os.getenv('RELEASE_TEST_NAMESPACE', ''),
    'RELEASE_TEST_ROUTE_DOMAIN': os.getenv('RELEASE_TEST_ROUTE_DOMAIN', ''),
    'RELEASE_TEST_RESULTS_PATH': os.getenv('RELEASE_TEST_RESULTS_PATH', ''),
    'RELEASE_TEST_CONTAINER_IMAGE': os.getenv(
        'RELEASE_TEST_CONTAINER_IMAGE', 'registry.access.redhat.com/ubi10/ubi-init:latest',
    ),
    'RELEASE_TEST_VM_DIR': os.getenv('RELEASE_TEST_VM_DIR', '/var/tmp/reqpm-release-tests'),
    'RELEASE_TEST_LIBVIRT_URI': os.getenv('RELEASE_TEST_LIBVIRT_URI', 'qemu:///system'),
    'RELEASE_TEST_IMAGE_URL': os.getenv(
        'RELEASE_TEST_IMAGE_URL',
        'https://cloud.centos.org/centos/10-stream/x86_64/images/CentOS-Stream-GenericCloud-10-20261215.0.x86_64.qcow2',
    ),
    'RELEASE_TEST_IMAGE_SHA256': os.getenv(
        'RELEASE_TEST_IMAGE_SHA256',
        '85f792e7758a40b5d14736c423e8f4a23a6f261ae718b2d7e512dfa87cd6eb77',
    ),
    'RELEASE_TEST_WEB_HOST': os.getenv('RELEASE_TEST_WEB_HOST', ''),
    'RELEASE_TEST_WEB_BIND': os.getenv('RELEASE_TEST_WEB_BIND', '0.0.0.0'),
    'RELEASE_TEST_WEB_PORT': int(os.getenv('RELEASE_TEST_WEB_PORT', '18043')),

    # Per-build memory limit enforced via systemd-run cgroup (e.g. '8G', '4096M').
    # Set to None / leave unset to apply no limit.
    'MOCK_MEMORY_LIMIT': os.getenv('MOCK_MEMORY_LIMIT') or None,
    # 'local' runs Mock inside the build worker; 'kubernetes' starts a pod per RPM build.
    'BUILD_EXECUTOR': os.getenv('BUILD_EXECUTOR', 'local'),
    'BUILD_TIMEOUT_SECONDS': BUILD_TIMEOUT_SECONDS,
    'BUILD_POD_MEMORY_REQUEST': os.getenv('BUILD_POD_MEMORY_REQUEST', '1Gi'),
    'BUILD_POD_CPU_LIMIT': os.getenv('BUILD_POD_CPU_LIMIT', '1'),
    'BUILD_POD_DISK_LIMIT': os.getenv('BUILD_POD_DISK_LIMIT', '20Gi'),
    # Used when no per-build memory limit is set in the application settings.
    'BUILD_POD_MEMORY_LIMIT': os.getenv('BUILD_POD_MEMORY_LIMIT', '8Gi'),
    # External address of the registry builder machines pull the image from;
    # remote builders are only used when this is set.
    'BUILDER_REGISTRY': os.getenv('BUILDER_REGISTRY', ''),
    'BUILDER_PULL_SERVICE_ACCOUNT': os.getenv('BUILDER_PULL_SERVICE_ACCOUNT', 'reqpm-builder-pull'),
    
    # GPG key management
    'GPG_KEYS_CACHE_DIR': os.getenv('GPG_KEYS_CACHE_DIR', str(BASE_DIR / 'data' / 'gpg_keys_cache')),
    'AUTO_UPDATE_GPG_KEYS': os.getenv('AUTO_UPDATE_GPG_KEYS', 'true').lower() in ('true', '1', 'yes'),
    'GPG_KEYS_MAX_AGE_DAYS': int(os.getenv('GPG_KEYS_MAX_AGE_DAYS', '7')),
    
    # Git settings
    'GIT_DEFAULT_BRANCH': os.getenv('GIT_DEFAULT_BRANCH', 'main'),
    'GIT_TIMEOUT': int(os.getenv('GIT_TIMEOUT', '300')),
    
    # Supported RHEL versions (default)
    'DEFAULT_RHEL_VERSIONS': ['8', '9'],
    
    # Build plugins
    'BUILD_PLUGINS': {
        'mock': 'backend.plugins.builders.mock.MockBuilder',
    },
    
    # Repository plugins
    'REPOSITORY_PLUGINS': {
        'createrepo_c': 'backend.plugins.repositories.createrepo.CreateRepoManager',
    },

    # AI-assisted build failure fixer (fallback after rule-based fixers).
    # Works with a local Ollama instance (CPU-only is fine) or any
    # OpenAI-compatible API.
    'AI_FIXER': {
        'ENABLED': os.getenv('AI_FIXER_ENABLED', 'false').lower() in ('true', '1', 'yes'),
        'BACKEND': os.getenv('AI_FIXER_BACKEND', 'ollama'),  # 'ollama' or 'openai'
        'BASE_URL': os.getenv('AI_FIXER_BASE_URL', 'http://localhost:11434'),
        'MODEL': os.getenv('AI_FIXER_MODEL', 'qwen2.5-coder:7b'),
        'API_KEY': os.getenv('AI_FIXER_API_KEY', ''),
        'TIMEOUT': int(os.getenv('AI_FIXER_TIMEOUT', '300')),
        'MAX_ATTEMPTS': int(os.getenv('AI_FIXER_MAX_ATTEMPTS', '3')),
        'MAX_CONCURRENT': int(os.getenv('AI_FIXER_MAX_CONCURRENT', '1')),
        'MAX_LOG_LINES': int(os.getenv('AI_FIXER_MAX_LOG_LINES', '120')),
    },

    # Periodic extras backfill scanner.
    # Runs from Celery beat and queues sync tasks for packages whose extras are
    # missing compared to PyPI metadata.
    'EXTRAS_SCAN_ENABLED': os.getenv('EXTRAS_SCAN_ENABLED', 'true').lower() in ('true', '1', 'yes'),
    'EXTRAS_SCAN_INTERVAL_SECONDS': int(os.getenv('EXTRAS_SCAN_INTERVAL_SECONDS', '3600')),
    'EXTRAS_SCAN_REQUEST_TIMEOUT': int(os.getenv('EXTRAS_SCAN_REQUEST_TIMEOUT', '8')),
    # 0 means unlimited per scan run.
    'EXTRAS_SCAN_MAX_REQUEUES': int(os.getenv('EXTRAS_SCAN_MAX_REQUEUES', '0')),
}

# Logging configuration
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '{levelname} {asctime} {module} {process:d} {thread:d} {message}',
            'style': '{',
        },
        'simple': {
            'format': '{levelname} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
        'file': {
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': BASE_DIR / 'logs' / 'reqpm.log',
            'maxBytes': 1024 * 1024 * 15,  # 15MB
            'backupCount': 10,
            'formatter': 'verbose',
        },
    },
    'root': {
        'handlers': ['console', 'file'],
        'level': os.getenv('LOG_LEVEL', 'INFO'),
    },
    'loggers': {
        'django': {
            'handlers': ['console', 'file'],
            'level': os.getenv('LOG_LEVEL', 'INFO'),
            'propagate': False,
        },
        'celery': {
            'handlers': ['console', 'file'],
            'level': os.getenv('LOG_LEVEL', 'INFO'),
            'propagate': False,
        },
        'reqpm': {
            'handlers': ['console', 'file'],
            'level': 'DEBUG' if DEBUG else 'INFO',
            'propagate': False,
        },
    },
}

# Create required directories (only for writable paths)
for dir_key in ['BUILD_ARTIFACTS_DIR', 'MOCK_CACHE_DIR', 'REPOSITORY_DIR', 'GIT_CACHE_DIR']:
    dir_path = Path(REQPM[dir_key])
    try:
        dir_path.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        # Skip if we don't have permission (production directories)
        pass

# Create logs directory
try:
    (BASE_DIR / 'logs').mkdir(exist_ok=True)
except PermissionError:
    pass
