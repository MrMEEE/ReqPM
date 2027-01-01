"""
ViewSets for Packages app
"""
import logging
import os
from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.http import FileResponse, Http404
from django.utils import timezone
from rest_framework import viewsets, status, filters, serializers
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import APIException
from django_filters.rest_framework import DjangoFilterBackend

from backend.apps.packages.models import (
    Package, PackageDependency, PackageBuild, SpecFileRevision, PackageLog, PackageExtra,
    AIFixAttempt,
)
from backend.apps.packages.serializers import (
    PackageListSerializer, PackageDetailSerializer,
    PackageCreateSerializer, PackageUpdateSerializer,
    PackageDependencySerializer, PackageDependentSerializer, PackageBuildSerializer,
    SpecFileRevisionSerializer, SpecFileCreateSerializer,
    PackageLogSerializer, PackageExtraSerializer, AIFixAttemptSerializer,
)
from backend.apps.packages.tasks import (
    generate_spec_file_task, update_package_metadata_task, sync_package_extras_task
)
from backend.apps.packages.artifact_cleanup import (
    wipe_package_artifacts_for_rebuild,
    wipe_package_build_artifacts_for_rebuild,
    reset_package_build_state,
)


logger = logging.getLogger(__name__)


class VersionChangeConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = 'version_change_conflict'


class VersionInvalidationError(APIException):
    status_code = status.HTTP_500_INTERNAL_SERVER_ERROR
    default_code = 'version_invalidation_failed'


class DistributionConversionSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=('distribution', 'local'))
    provider = serializers.DictField(required=False, allow_null=True)
    force = serializers.BooleanField(default=False)
    upgrade = serializers.BooleanField(default=False)
    cancel_build_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1), default=list,
    )
    confirm = serializers.BooleanField()

    def validate(self, attrs):
        if not attrs['confirm']:
            raise serializers.ValidationError('Confirmation is required.')
        if attrs['mode'] == 'distribution' and not attrs.get('provider'):
            raise serializers.ValidationError('Select a distribution provider.')
        if attrs['upgrade'] and attrs['mode'] != 'distribution':
            raise serializers.ValidationError('Only distribution providers can be upgraded.')
        return attrs


class PackageViewSet(viewsets.ModelViewSet):
    """
    ViewSet for Package model
    
    list: Get all packages
    create: Create a new package
    retrieve: Get package details with dependencies and builds
    update: Update package
    destroy: Delete package
    
    Custom actions:
    - generate_spec: Generate spec file from PyPI metadata
    - update_metadata: Update package metadata from PyPI
    - dependencies: Get/manage package dependencies
    - builds: Get build history
    - spec_files: Get/create spec file revisions
    """
    
    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['project', 'package_type', 'status', 'build_order']
    search_fields = ['name', 'description']
    ordering_fields = ['name', 'build_order', 'created_at', 'updated_at']
    ordering = ['build_order', 'name']
    
    def get_queryset(self):
        """Get packages for projects accessible by user"""
        user = self.request.user
        
        queryset = Package.objects.select_related('project')
        if self.action == 'list':
            from backend.apps.packages.list_cache import package_list_queryset
            queryset = package_list_queryset(queryset)
            if self.request.query_params.get('distribution_updates') == 'true':
                queryset = queryset.filter(distribution_update_available=True)
        elif self.action == 'retrieve':
            queryset = queryset.prefetch_related('dependents', 'extras')
        if user.is_staff:
            return queryset

        # Users see packages from their projects
        return queryset.filter(
            Q(project__owner=user) | Q(project__collaborators__user=user)
        ).distinct()

    def list(self, request, *args, **kwargs):
        from backend.apps.packages.list_cache import LIST_CACHE_SECONDS, package_list_cache_key

        # Recheck access even on a hit, including collaborator removal.
        project_ids = sorted(self.get_queryset().order_by().values_list('project_id', flat=True).distinct())
        scope = f'{request.user.pk}:{project_ids}:{request.query_params.urlencode()}'
        key = package_list_cache_key(scope=scope)
        data = cache.get(key)
        if data is None:
            response = super().list(request, *args, **kwargs)
            cache.set(key, response.data, timeout=LIST_CACHE_SECONDS)
            return response
        return Response(data)
    
    def get_serializer_class(self):
        """Return appropriate serializer based on action"""
        if self.action == 'list':
            return PackageListSerializer
        elif self.action == 'create':
            return PackageCreateSerializer
        elif self.action in ['update', 'partial_update']:
            return PackageUpdateSerializer
        else:
            return PackageDetailSerializer

    def perform_update(self, serializer):
        """Run cleanup/reset pipeline when package version is changed via generic update APIs."""
        package = serializer.instance
        old_version = package.version
        new_version = serializer.validated_data.get('version')
        if new_version and new_version != old_version:
            cleanup, _ = self._change_version(package, new_version, serializer=serializer)

            from backend.apps.projects.tasks import resolve_dependencies_task

            generate_spec_file_task.delay(package.id, force=True)
            resolve_dependencies_task.delay(package.project.id)

            logger.info(
                "Updated %s version via generic update %s -> %s; cleanup=%s",
                package.name,
                old_version,
                new_version,
                cleanup,
            )
        else:
            serializer.save()

    def _change_version(self, package, new_version, serializer=None):
        from backend.apps.builds.models import BuildQueue
        from backend.apps.packages.tasks import log_package, send_package_update
        from backend.apps.packages.version_invalidation import (
            dependent_packages, invalidate_built_dependents, lock_project_builds,
        )

        if package.git_requirement:
            raise VersionChangeConflict('Git package versions come from their source commit; fetch or rebuild to refresh.')
        if package.distribution_selection:
            raise VersionChangeConflict('Convert this package to a local build before changing its version.')
        invalidated = []
        errors = []
        cleanup = None
        with lock_project_builds(package.project_id):
            current = Package.objects.select_for_update().get(pk=package.pk)
            if current.distribution_selection:
                raise VersionChangeConflict('Convert this package to a local build before changing its version.')
            if current.version == new_version:
                if serializer is not None:
                    serializer.instance = current
                    serializer.save()
                package.refresh_from_db()
                return cleanup, invalidated

            dependents = dependent_packages(current)
            busy = [
                item.name for item in [current, *dependents]
                if item.build_status in ('building', 'fixing', 'pending')
            ]
            busy.extend(BuildQueue.objects.filter(
                package_id__in=[current.pk, *(item.pk for item in dependents)],
                status__in=('pending', 'queued', 'building', 'blocked'),
            ).values_list('package__name', flat=True))
            busy = list(dict.fromkeys(busy))
            if busy:
                raise VersionChangeConflict(
                    'Cannot change version while affected builds are active or queued: '
                    + ', '.join(busy)
                )
            invalidated, errors = invalidate_built_dependents(current, dependents)
            if not errors:
                cleanup = wipe_package_artifacts_for_rebuild(current, reason='change-version')
                if serializer is None:
                    current.version = new_version
                    current.save(update_fields=['version'])
                else:
                    serializer.instance = current
                    serializer.save()
                reset_package_build_state(current)
                package.refresh_from_db()

        for package_id in invalidated:
            reason = 'attempted version change' if errors else 'version change'
            log_package(package_id, 'warning', f'Build invalidated by {reason} of {package.name}')
            send_package_update(package_id)
        if errors:
            logger.error('Failed to invalidate dependents of %s: %s', package.pk, errors)
            raise VersionInvalidationError(
                'Version was not changed because dependent artifacts could not be removed: '
                + '; '.join(errors)
            )
        return cleanup, invalidated

    @action(detail=True, methods=['post'], url_path='convert-distribution')
    def convert_distribution(self, request, pk=None):
        from backend.apps.packages.distribution_conversion import (
            DistributionBuildConflict, DistributionConversionError, convert_distribution,
            notify_distribution_conversion, reschedule_distribution_builds,
        )
        from backend.apps.packages.tasks import trigger_waiting_builds

        package = self.get_object()
        serializer = DistributionConversionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            package, changed, errors = convert_distribution(
                package.pk,
                provider=data.get('provider') if data['mode'] == 'distribution' else None,
                force=data['force'], user=request.user, upgrade=data['upgrade'],
                cancel_build_ids=data['cancel_build_ids'],
            )
        except DistributionBuildConflict as exc:
            return Response({
                'detail': str(exc), 'code': 'affected_builds_active',
                'affected_builds': exc.affected_builds,
            }, status=status.HTTP_409_CONFLICT)
        except DistributionConversionError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
        notify_distribution_conversion(package, changed)
        if errors:
            logger.error('Distribution conversion of %s failed: %s', package.pk, errors)
            return Response(
                {'detail': 'Conversion failed while removing build artifacts: ' + '; '.join(errors)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        rebuild_ids = set(changed) if data['upgrade'] else set(data['cancel_build_ids']) & set(changed)
        if data['upgrade']:
            rebuild_ids.discard(package.pk)
        queued = reschedule_distribution_builds(rebuild_ids)
        if package.distribution_selection and not data['upgrade']:
            trigger_waiting_builds(package.pk)
        elif not package.distribution_selection and package.pk not in queued and not package.spec_revisions.exists():
            generate_spec_file_task.delay(package.pk)
        return Response({
            'detail': 'Package source changed and affected builds rescheduled.' if data['cancel_build_ids']
            else 'Distribution updated and affected local builds queued.' if data['upgrade'] else 'Package source changed.',
            'invalidated_packages': changed, 'rebuild_queued': queued,
        })
    
    @action(detail=True, methods=['post'])
    def generate_spec(self, request, pk=None):
        """
        Generate spec file from PyPI metadata
        
        POST /api/packages/{id}/generate_spec/
        Body: {"force": true}  # Optional, to regenerate existing spec
        """
        package = self.get_object()
        if package.distribution_selection:
            return Response({'detail': 'Convert this package to a local build first.'}, status=status.HTTP_409_CONFLICT)
        force = request.data.get('force', False)
        
        # Trigger spec generation
        generate_spec_file_task.delay(package.id, force=force)
        
        return Response({
            'detail': 'Spec file generation triggered',
            'package_id': package.id
        })
    
    @action(detail=True, methods=['post'])
    def update_metadata(self, request, pk=None):
        """
        Update package metadata from PyPI
        
        POST /api/packages/{id}/update_metadata/
        """
        package = self.get_object()
        
        # Trigger metadata update
        update_package_metadata_task.delay(package.id)
        
        return Response({
            'detail': 'Metadata update triggered',
            'package_id': package.id
        })
    
    @action(detail=True, methods=['post'])
    def fetch_source(self, request, pk=None):
        """
        Fetch source files for a package
        
        POST /api/packages/{id}/fetch_source/
        """
        from backend.apps.packages.tasks import fetch_package_source_task
        
        package = self.get_object()
        if package.distribution_selection:
            return Response({'detail': 'Convert this package to a local build first.'}, status=status.HTTP_409_CONFLICT)
        if package.source_update_spec_pending:
            return Response({'detail': 'Generate the updated spec before fetching sources.'}, status=status.HTTP_409_CONFLICT)
        
        # Trigger source fetching
        fetch_package_source_task.delay(package.id)
        
        return Response({
            'detail': 'Source fetching triggered',
            'package_id': package.id
        })
    
    @action(detail=True, methods=['get'])
    def dependencies(self, request, pk=None):
        """
        Get package dependencies in both directions
        
        GET /api/packages/{id}/dependencies/
        Returns {"depends_on": [...], "required_by": [...]}
        """
        package = self.get_object()
        depends_on = package.dependencies.select_related('depends_on').order_by('depends_on__name')
        required_by = package.dependents.select_related('package').order_by('package__name')

        return Response({
            'depends_on': PackageDependencySerializer(depends_on, many=True).data,
            'required_by': PackageDependentSerializer(required_by, many=True).data,
        })

    @action(detail=True, methods=['post'])
    def recalculate_dependencies(self, request, pk=None):
        """Refresh runtime links and clear build links for rediscovery on the next build."""
        from backend.apps.packages.dependency_resolution import (
            DependencyRecalculationConflict, DependencyRecalculationError,
            recalculate_dependencies,
        )
        from backend.apps.packages.tasks import log_package, send_package_update, prepare_discovered_dependency_task

        package = self.get_object()
        if package.build_status in ('building', 'fixing', 'pending'):
            return Response(
                {'detail': 'Cannot recalculate dependencies while a build is active or pending.'},
                status=status.HTTP_409_CONFLICT,
            )
        try:
            created_ids = recalculate_dependencies(package)
        except DependencyRecalculationError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
        except DependencyRecalculationConflict as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_409_CONFLICT)

        for dependency_id in created_ids:
            prepare_discovered_dependency_task.delay(dependency_id, auto_build=False)
        log_package(package.id, 'info',
                    'Recalculated runtime dependencies; build dependencies will be rediscovered on the next build')
        send_package_update(package.id)
        return Response({
            'detail': 'Runtime dependencies recalculated. Build dependencies will be rediscovered on the next build.',
        })
    
    @action(detail=True, methods=['get'])
    def builds(self, request, pk=None):
        """
        Get package build history from build queue
        
        GET /api/packages/{id}/builds/
        Query params:
        - rhel_version: Filter by RHEL version
        - status: Filter by status (completed, failed, etc.)
        """
        from backend.apps.builds.models import BuildQueue
        from backend.apps.builds.serializers import BuildQueueSerializer
        
        package = self.get_object()
        queue_items = BuildQueue.objects.filter(package=package)
        
        # Filter by query params
        rhel_version = request.query_params.get('rhel_version')
        if rhel_version:
            queue_items = queue_items.filter(rhel_version=rhel_version)
        
        status_filter = request.query_params.get('status')
        if status_filter:
            queue_items = queue_items.filter(status=status_filter)
        
        queue_items = queue_items.select_related('build_job', 'package').order_by('-completed_at')
        serializer = BuildQueueSerializer(queue_items, many=True)
        
        return Response(serializer.data)
    
    @action(detail=True, methods=['get', 'post'])
    def spec_files(self, request, pk=None):
        """
        Get or create spec file revisions
        
        GET /api/packages/{id}/spec_files/ - List all spec revisions
        POST /api/packages/{id}/spec_files/ - Create new revision
        Body: {"content": "...", "changelog": "..."}
        """
        package = self.get_object()
        
        if request.method == 'GET':
            spec_files = package.spec_revisions.order_by('-created_at')
            serializer = SpecFileRevisionSerializer(spec_files, many=True)
            return Response(serializer.data)
        
        elif request.method == 'POST':
            serializer = SpecFileCreateSerializer(
                data=request.data,
                context={'package': package, 'request': request}
            )
            if serializer.is_valid():
                serializer.save()
                return Response(serializer.data, status=status.HTTP_201_CREATED)
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['get'])
    def ai_attempts(self, request, pk=None):
        """
        List recorded AI fixer exchanges (newest first).

        GET /api/packages/{id}/ai_attempts/?limit=50
        """
        from backend.core.ai_fixer import expire_abandoned_attempts

        package = self.get_object()
        expire_abandoned_attempts(package.id)
        try:
            limit = max(1, min(200, int(request.query_params.get('limit', 50))))
        except (TypeError, ValueError):
            limit = 50
        attempts = (
            package.ai_attempts.select_related('created_by', 'revision')
            .order_by('-created_at')[:limit]
        )
        return Response(AIFixAttemptSerializer(attempts, many=True).data)

    @action(detail=True, methods=['post'], url_path=r'ai_attempts/(?P<attempt_id>[^/.]+)/reply')
    def ai_attempt_reply(self, request, pk=None, attempt_id=None):
        """
        Reply to an AI fixer answer with more information and ask it again.

        POST /api/packages/{id}/ai_attempts/{attempt_id}/reply/
        Body: {"message": "...", "rebuild": true}
        """
        from backend.apps.packages.tasks import ai_fixer_reply_task
        from backend.core import ai_fixer

        package = self.get_object()
        ai_fixer.expire_abandoned_attempts(package.id)
        try:
            parent = package.ai_attempts.get(id=attempt_id)
        except AIFixAttempt.DoesNotExist:
            return Response({'detail': 'AI attempt not found for this package'}, status=status.HTTP_404_NOT_FOUND)

        message = str(request.data.get('message', '') or '').strip()
        if not message:
            return Response({'detail': 'message is required'}, status=status.HTTP_400_BAD_REQUEST)
        if len(message) > 4000:
            return Response({'detail': 'message is too long (max 4000 characters)'}, status=status.HTTP_400_BAD_REQUEST)
        if not ai_fixer.is_enabled():
            return Response({'detail': 'The AI fixer is disabled in settings'}, status=status.HTTP_400_BAD_REQUEST)
        if parent.status in (AIFixAttempt.Status.PENDING, AIFixAttempt.Status.RUNNING):
            return Response({'detail': 'Wait for the AI to answer before replying'}, status=status.HTTP_409_CONFLICT)
        if not package.spec_revisions.exists():
            return Response({'detail': 'Package has no spec file'}, status=status.HTTP_400_BAD_REQUEST)

        rebuild = request.data.get('rebuild', True)
        if isinstance(rebuild, str):
            rebuild = rebuild.strip().lower() in ('1', 'true', 'yes', 'on')

        attempt = AIFixAttempt.objects.create(
            package=package,
            parent=parent,
            source=AIFixAttempt.Source.USER_REPLY,
            status=AIFixAttempt.Status.PENDING,
            user_message=message,
            rebuild_requested=bool(rebuild),
            created_by=request.user if request.user.is_authenticated else None,
        )
        ai_fixer_reply_task.delay(attempt.id)
        return Response(AIFixAttemptSerializer(attempt).data, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['post'], url_path=r'spec_files/(?P<revision_id>[^/.]+)/ai_feedback')
    def spec_file_ai_feedback(self, request, pk=None, revision_id=None):
        """
        Record user feedback for an AI-generated fix revision.

        POST /api/packages/{id}/spec_files/{revision_id}/ai_feedback/
        Body: {"feedback": "correct"|"wrong", "note": "optional"}
        """
        package = self.get_object()
        try:
            revision = package.spec_revisions.get(id=revision_id)
        except SpecFileRevision.DoesNotExist:
            return Response({'detail': 'Spec revision not found for this package'}, status=status.HTTP_404_NOT_FOUND)

        feedback = str(request.data.get('feedback', '')).strip().lower()
        note = str(request.data.get('note', '') or '').strip()
        if feedback not in ('correct', 'wrong'):
            return Response({'detail': 'feedback must be "correct" or "wrong"'}, status=status.HTTP_400_BAD_REQUEST)

        revision.ai_feedback = feedback
        revision.ai_feedback_note = note
        revision.ai_feedback_by = request.user
        revision.ai_feedback_at = timezone.now()
        revision.save(update_fields=['ai_feedback', 'ai_feedback_note', 'ai_feedback_by', 'ai_feedback_at'])

        return Response({'detail': f'AI feedback saved as {feedback}', 'revision_id': revision.id})

    @action(detail=True, methods=['post'], url_path=r'spec_files/(?P<revision_id>[^/.]+)/ai-feedback')
    def spec_file_ai_feedback_alias(self, request, pk=None, revision_id=None):
        """Compatibility alias for ai_feedback endpoint."""
        return self.spec_file_ai_feedback(request, pk=pk, revision_id=revision_id)

    @action(detail=True, methods=['post'], url_path=r'spec_files/(?P<revision_id>[^/.]+)/teach_ai')
    def spec_file_teach_ai(self, request, pk=None, revision_id=None):
        """
        Mark a spec revision as a learning example for AI few-shot retrieval.

        POST /api/packages/{id}/spec_files/{revision_id}/teach_ai/
        Body: {"note": "optional teaching note"}
        """
        package = self.get_object()
        try:
            revision = package.spec_revisions.get(id=revision_id)
        except SpecFileRevision.DoesNotExist:
            return Response({'detail': 'Spec revision not found for this package'}, status=status.HTTP_404_NOT_FOUND)

        note = str(request.data.get('note', '') or '').strip()

        # Build a lightweight error fingerprint when missing so this taught
        # revision can be retrieved for similar future failures.
        if not revision.fix_context:
            try:
                from backend.core import ai_fixer

                build_log = package.build_log or ''
                root_log = package.build_root_log or ''
                error_ctx = ai_fixer.extract_error_context(build_log, root_log, 120)
                keywords = sorted(ai_fixer._extract_keywords(error_ctx)) if error_ctx else []
                revision.fix_context = {
                    'error_excerpt': (error_ctx or '')[:400],
                    'error_keywords': keywords,
                    'actions': ['manual_taught_fix'],
                    'taught': True,
                    'teaching_note': note,
                }
            except Exception:
                revision.fix_context = {
                    'error_excerpt': (package.build_error_message or '')[:400],
                    'error_keywords': [],
                    'actions': ['manual_taught_fix'],
                    'taught': True,
                    'teaching_note': note,
                }
        else:
            ctx = dict(revision.fix_context or {})
            actions = list(ctx.get('actions') or [])
            if 'manual_taught_fix' not in actions:
                actions.append('manual_taught_fix')
            ctx['actions'] = actions
            ctx['taught'] = True
            ctx['teaching_note'] = note
            revision.fix_context = ctx

        revision.ai_taught = True
        revision.ai_taught_note = note
        revision.ai_taught_by = request.user
        revision.ai_taught_at = timezone.now()
        revision.save(update_fields=[
            'fix_context', 'ai_taught', 'ai_taught_note', 'ai_taught_by', 'ai_taught_at'
        ])

        return Response({'detail': 'Revision marked as AI teaching example', 'revision_id': revision.id})

    @action(detail=True, methods=['post'], url_path=r'spec_files/(?P<revision_id>[^/.]+)/teach-ai')
    def spec_file_teach_ai_alias(self, request, pk=None, revision_id=None):
        """Compatibility alias for teach_ai endpoint."""
        return self.spec_file_teach_ai(request, pk=pk, revision_id=revision_id)
    
    @action(detail=True, methods=['get'], url_path='spec_files/latest')
    def latest_spec(self, request, pk=None):
        """
        Get latest spec file content
        
        GET /api/packages/{id}/spec_files/latest/
        """
        package = self.get_object()
        latest = package.spec_files.order_by('-created_at').first()
        
        if not latest:
            return Response(
                {'detail': 'No spec file found'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        serializer = SpecFileRevisionSerializer(latest)
        return Response(serializer.data)
    
    @action(detail=True, methods=['get'])
    def logs(self, request, pk=None):
        """
        Get package logs
        
        GET /api/packages/{id}/logs/
        Query params:
        - level: Filter by log level (debug, info, warning, error)
        - limit: Number of logs to return (default: 100)
        """
        package = self.get_object()
        logs = package.logs.all()
        
        # Filter by level if provided
        level = request.query_params.get('level')
        if level:
            logs = logs.filter(level=level)
        
        # Limit results
        limit = int(request.query_params.get('limit', 100))
        logs = logs.order_by('-timestamp')[:limit]
        
        serializer = PackageLogSerializer(logs, many=True)
        return Response(serializer.data)
    
    @action(detail=True, methods=['post'])
    def build_package(self, request, pk=None):
        """
        Build a single package
        
        POST /api/packages/{id}/build_package/
        """
        from backend.apps.packages.tasks import build_single_package_task
        from backend.apps.packages.distribution_conversion import dependency_satisfied
        from backend.apps.packages.version_invalidation import lock_project_builds
        from backend.apps.builds.remote import validate_build_target
        
        package = self.get_object()
        try:
            build_target = validate_build_target(request.data.get('build_target', 'auto'))
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        with lock_project_builds(package.project_id):
            package.refresh_from_db()
            if package.distribution_selection:
                return Response({'detail': 'Convert this package to a local build first.'}, status=status.HTTP_409_CONFLICT)
            if package.source_update_spec_pending:
                return Response({'detail': 'Generate the updated spec before building.'}, status=status.HTTP_409_CONFLICT)
            if package.build_status in ('building', 'fixing', 'pending'):
                return Response({'detail': 'A build or fix is already active or queued.'}, status=status.HTTP_409_CONFLICT)
            if not package.spec_revisions.exists():
                return Response(
                    {'detail': 'Package must have a spec file before building'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if not package.source_fetched:
                return Response(
                    {'detail': 'Package source must be fetched before building'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            unbuilt_deps = [
                dep.depends_on.name for dep in package.dependencies.select_related('depends_on__project')
                if dep.depends_on and not dependency_satisfied(dep.depends_on)
            ]
            package.archive_build_logs()
            package.build_status = 'waiting_for_deps' if unbuilt_deps else 'pending'
            package.build_error_message = ''
            package.build_target = build_target
            package.save(update_fields=[
                'build_status', 'build_error_message', 'build_target', 'build_log', 'build_root_log', 'build_state_log',
                'last_build_log', 'last_build_root_log', 'last_build_state_log',
            ])
        from backend.apps.packages.tasks import send_package_update
        send_package_update(package.id)
        if unbuilt_deps:
            
            return Response({
                'detail': f'Package queued, waiting for dependencies: {", ".join(unbuilt_deps)}',
                'package_id': package.id,
                'status': 'waiting_for_deps',
                'unbuilt_dependencies': unbuilt_deps
            })
        
        build_single_package_task.delay(package.id)
        
        return Response({
            'detail': 'Package build triggered',
            'package_id': package.id,
            'status': 'pending'
        })
    
    @action(detail=True, methods=['post'])
    def cancel_build(self, request, pk=None):
        """
        Cancel a waiting/pending/building package
        
        POST /api/packages/{id}/cancel_build/
        
        For waiting/pending builds: sets status to not_built
        For actively building builds: attempts to revoke the Celery task and marks as failed
        """
        from backend.apps.packages.version_invalidation import lock_project_builds
        package = self.get_object()
        with lock_project_builds(package.project_id):
            package.refresh_from_db()
            if package.build_status not in ['waiting_for_deps', 'dep_build_pending', 'missing_packages', 'pending', 'building', 'fixing']:
                return Response(
                    {'detail': f'Cannot cancel build in state: {package.build_status}'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if package.build_status == 'building':
                from celery import current_app
                from django.utils import timezone

                inspect = current_app.control.inspect()
                active_tasks = inspect.active()
                if active_tasks:
                    for tasks in active_tasks.values():
                        for task in tasks:
                            if task.get('name') == 'backend.apps.packages.tasks.build_single_package_task':
                                args = task.get('args', [])
                                if args and args[0] == package.id:
                                    current_app.control.revoke(task['id'], terminate=True, signal='SIGKILL')

                from backend.apps.builds.remote import cancel_package_builds
                cancel_package_builds(package.id)
                if settings.REQPM.get('BUILD_EXECUTOR') == 'kubernetes':
                    from backend.apps.packages.tasks import delete_build_pods_task
                    delete_build_pods_task.delay(package.id)

                from backend.apps.builds.concurrency import limiter
                limiter.force_release(f"build_package_{package.id}")
                package.build_status = 'failed'
                package.build_completed_at = timezone.now()
                package.build_error_message = 'Build cancelled by user'
                if not package.build_log:
                    package.build_log = 'Build cancelled by user'
                else:
                    package.build_log += '\n\n=== Build cancelled by user ==='
            else:
                package.archive_build_logs()
                package.build_status = 'not_built'
                package.build_started_at = None
                package.build_completed_at = None
                package.build_error_message = ''
            package.autofix_context = {}
            package.save(update_fields=[
                'build_status', 'build_started_at', 'build_completed_at', 'build_error_message',
                'build_log', 'build_root_log', 'build_state_log',
                'last_build_log', 'last_build_root_log', 'last_build_state_log', 'autofix_context',
            ])
        
        from backend.apps.packages.tasks import send_package_update
        send_package_update(package.id)
        
        return Response({
            'detail': 'Build cancelled',
            'package_id': package.id,
            'status': package.build_status
        })
    
    @action(detail=True, methods=['post'])
    def rebuild_package(self, request, pk=None):
        """
        Rebuild a package (same as build but no dependency checks)
        
        POST /api/packages/{id}/rebuild_package/
        """
        from backend.apps.packages.tasks import build_single_package_task, mark_dependents_waiting_for_rebuild
        from backend.apps.packages.version_invalidation import lock_project_builds
        from backend.apps.builds.remote import validate_build_target
        
        package = self.get_object()
        try:
            build_target = validate_build_target(request.data.get('build_target', 'auto'))
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        with lock_project_builds(package.project_id):
            package.refresh_from_db()
            if package.distribution_selection:
                return Response({'detail': 'Convert this package to a local build first.'}, status=status.HTTP_409_CONFLICT)
            if package.source_update_spec_pending:
                return Response({'detail': 'Generate the updated spec before building.'}, status=status.HTTP_409_CONFLICT)
            if package.build_status in ('building', 'fixing', 'pending'):
                return Response({'detail': 'A build or fix is already active or queued.'}, status=status.HTTP_409_CONFLICT)
            if not package.spec_revisions.exists():
                return Response(
                    {'detail': 'Package must have a spec file before building'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if not package.source_fetched:
                return Response(
                    {'detail': 'Package source must be fetched before building'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            cleanup = wipe_package_build_artifacts_for_rebuild(package, reason='manual-rebuild', keep_builds=True)
            reset_package_build_state(package)
            moved_waiting = mark_dependents_waiting_for_rebuild(package.id, reason='dependency rebuild in progress')
            package.archive_build_logs()
            package.build_status = 'pending'
            package.build_error_message = ''
            package.build_target = build_target
            package.save(update_fields=[
                'build_status', 'build_error_message', 'build_target', 'build_log', 'build_root_log', 'build_state_log',
                'last_build_log', 'last_build_root_log', 'last_build_state_log',
            ])
        
        from backend.apps.packages.tasks import send_package_update
        send_package_update(package.id)
        
        build_single_package_task.delay(package.id)
        
        return Response({
            'detail': 'Package rebuild triggered',
            'package_id': package.id,
            'status': 'pending',
            'cleanup': cleanup,
            'dependents_waiting': moved_waiting,
        })

    @action(detail=True, methods=['post', 'delete'], url_path='ignore-version-requirement')
    def ignore_version_requirement(self, request, pk=None):
        """
        Patch the spec so upstream version requirements on one dependency are ignored
        (POST) or restored (DELETE), then rebuild.

        POST|DELETE /api/packages/{id}/ignore-version-requirement/
        Body: {"dependency": "setuptools-scm", "rebuild": true}
        """
        from backend.apps.packages.tasks import (
            build_single_package_task, log_package, mark_dependents_waiting_for_rebuild, send_package_update,
        )
        from backend.apps.packages.version_relax import (
            add_ignore_version_requirement, remove_ignore_version_requirement, normalize_dependency_name,
        )
        from backend.apps.packages.version_invalidation import lock_project_builds
        from packaging.utils import canonicalize_name

        package = self.get_object()
        removing = request.method == 'DELETE'
        dependency = request.data.get('dependency', '')
        with lock_project_builds(package.project_id):
            package.refresh_from_db()
            if package.distribution_selection:
                return Response({'detail': 'Convert this package to a local build first.'}, status=status.HTTP_409_CONFLICT)
            latest = package.spec_revisions.order_by('-created_at', '-id').first()
            if not latest:
                return Response({'detail': 'Package must have a spec file first'}, status=status.HTTP_400_BAD_REQUEST)
            try:
                normalized = normalize_dependency_name(dependency)
                for relation in package.dependencies.select_related('depends_on'):
                    provider = relation.depends_on
                    if (
                        canonicalize_name(provider.python_name or provider.name) == normalized
                        and str(package.pk) in provider.distribution_selection.get('overrides', {})
                    ):
                        return Response(
                            {'detail': 'This override belongs to a distribution selection; convert that dependency back to local to restore it.'},
                            status=status.HTTP_409_CONFLICT,
                        )
                if removing:
                    new_content, changed = remove_ignore_version_requirement(latest.content, dependency)
                else:
                    new_content, changed = add_ignore_version_requirement(latest.content, dependency)
            except ValueError as exc:
                return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

            if changed:
                verb = 'Restore' if removing else 'Ignore'
                SpecFileRevision.objects.create(
                    package=package,
                    content=new_content,
                    commit_message=f'{verb} upstream version requirements on {dependency}',
                    created_by=request.user if request.user.is_authenticated else None,
                )
                log_package(
                    package.id, 'info',
                    f'Spec patched to {"restore" if removing else "ignore"} version requirements on {dependency}',
                )
            rebuild = request.data.get('rebuild', True) not in (False, 'false', '0', 0)
            rebuilding = bool(
                changed and rebuild and package.source_fetched
                and package.build_status not in ('building', 'fixing', 'pending')
            )
            if rebuilding:
                wipe_package_build_artifacts_for_rebuild(
                    package, reason='ignore-version-requirement', keep_builds=True)
                reset_package_build_state(package)
                mark_dependents_waiting_for_rebuild(package.id, reason='dependency rebuild in progress')
                package.build_status = 'pending'
                package.save(update_fields=['build_status'])
        send_package_update(package.id)
        if rebuilding:
            build_single_package_task.delay(package.id)

        if removing:
            detail = (
                f'Restored version requirements on {dependency}' if changed
                else f'Version requirements on {dependency} were not being ignored'
            )
        else:
            detail = (
                f'Ignoring version requirements on {dependency}' if changed
                else f'Version requirements on {dependency} were already ignored'
            )
        return Response({'detail': detail, 'changed': changed, 'rebuilding': rebuilding})

    @action(detail=True, methods=['post'])
    def fix_and_rebuild(self, request, pk=None):
        """
        Apply automated spec fixes for known error categories and rebuild.

        POST /api/packages/{id}/fix_and_rebuild/
        """
        from backend.apps.packages.tasks import fix_and_rebuild_task, mark_dependents_waiting_for_rebuild
        from backend.apps.packages.version_invalidation import lock_project_builds
        from backend.apps.builds.remote import validate_build_target

        package = self.get_object()
        try:
            build_target = validate_build_target(request.data.get('build_target', 'auto'))
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        with lock_project_builds(package.project_id):
            package.refresh_from_db()
            if package.distribution_selection:
                return Response({'detail': 'Convert this package to a local build first.'}, status=status.HTTP_409_CONFLICT)
            if package.build_status in ('building', 'fixing', 'pending'):
                return Response({'detail': 'A build or fix is already active or queued.'}, status=status.HTTP_409_CONFLICT)
            if not package.spec_revisions.exists():
                return Response(
                    {'detail': 'Package must have a spec file before building'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if not package.source_fetched:
                return Response(
                    {'detail': 'Package source must be fetched before building'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            cleanup = wipe_package_build_artifacts_for_rebuild(package, reason='fix-and-rebuild', keep_builds=True)
            analyzed_errors = package.analyzed_errors
            reset_package_build_state(package)
            moved_waiting = mark_dependents_waiting_for_rebuild(package.id, reason='dependency rebuild in progress')
            package.build_status = 'pending'
            package.analyzed_errors = analyzed_errors
            package.build_target = build_target
            package.save(update_fields=['build_status', 'analyzed_errors', 'build_target'])

        fix_and_rebuild_task.delay(package.id)

        return Response({
            'detail': 'Fix & rebuild triggered',
            'package_id': package.id,
            'cleanup': cleanup,
            'dependents_waiting': moved_waiting,
        })

    @action(detail=True, methods=['get'])
    def build_status(self, request, pk=None):
        """
        Get package build status
        
        GET /api/packages/{id}/build_status/
        """
        package = self.get_object()
        
        return Response({
            'package_id': package.id,
            'package_name': package.name,
            'build_status': package.build_status,
            'build_started_at': package.build_started_at,
            'build_completed_at': package.build_completed_at,
            'build_error_message': package.build_error_message,
            'srpm_path': package.srpm_path,
            'rpm_path': package.rpm_path,
        })
    
    @action(detail=True, methods=['get'])
    def extras(self, request, pk=None):
        """
        Get available extras for this package
        
        GET /api/packages/{id}/extras/
        """
        package = self.get_object()
        extras = package.extras.all()
        serializer = PackageExtraSerializer(extras, many=True)
        return Response(serializer.data)
    
    @action(detail=True, methods=['post'])
    def sync_extras(self, request, pk=None):
        """
        Sync extras from PyPI metadata
        
        POST /api/packages/{id}/sync_extras/
        """
        from backend.apps.packages.tasks import sync_package_extras_task
        
        package = self.get_object()
        task = sync_package_extras_task.delay(package.id)
        
        return Response({
            'message': 'Extras sync started',
            'task_id': task.id
        }, status=status.HTTP_202_ACCEPTED)
    
    @action(detail=True, methods=['patch'], url_path='extras/(?P<extra_id>[^/.]+)')
    def update_extra(self, request, pk=None, extra_id=None):
        """
        Update an extra (enable/disable)
        
        PATCH /api/packages/{id}/extras/{extra_id}/
        Body: { "enabled": true/false }
        """
        from backend.apps.packages.models import PackageExtra
        
        package = self.get_object()
        
        try:
            extra = package.extras.get(id=extra_id)
        except PackageExtra.DoesNotExist:
            return Response(
                {'error': 'Extra not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        serializer = PackageExtraSerializer(extra, data=request.data, partial=True)
        if serializer.is_valid():
            from django.db import transaction
            from backend.apps.packages.version_invalidation import lock_project_builds
            with lock_project_builds(package.project_id):
                package.refresh_from_db()
                extra.refresh_from_db()
                if package.distribution_selection and (
                    'enabled' in serializer.validated_data
                    and serializer.validated_data['enabled'] != extra.enabled
                ):
                    return Response(
                        {'error': 'Convert this package to a local build before changing extras.'},
                        status=status.HTTP_409_CONFLICT,
                    )
                if package.git_requirement and serializer.validated_data.get('enabled') is False:
                    from packaging.utils import canonicalize_name
                    if canonicalize_name(extra.name) in {
                        canonicalize_name(name) for name in package.requested_extras
                    }:
                        return Response(
                            {'error': 'This extra is required by the imported Git requirement.'},
                            status=status.HTTP_409_CONFLICT,
                        )
                old_enabled = extra.enabled
                serializer.save()

                if 'enabled' in request.data and old_enabled != extra.enabled:
                    from backend.apps.projects.tasks import resolve_dependencies_task

                    cleanup = (
                        wipe_package_build_artifacts_for_rebuild(package, reason='extra-toggle', strict=True)
                        if package.git_requirement
                        else wipe_package_artifacts_for_rebuild(package, reason='extra-toggle')
                    )
                    reset_package_build_state(package)
                    transaction.on_commit(lambda: generate_spec_file_task.delay(package.id, force=True))
                    transaction.on_commit(lambda: resolve_dependencies_task.delay(package.project_id))
                    logger.info(
                        "Extra toggle for %s (%s=%s) triggered cleanup=%s",
                        package.name, extra.name, extra.enabled, cleanup,
                    )
            
            return Response(serializer.data)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    @action(detail=True, methods=['get'], url_path='versions')
    def get_versions(self, request, pk=None):
        """
        Get available versions for a package from PyPI
        
        GET /api/packages/{id}/versions/
        """
        package = self.get_object()
        if package.git_requirement:
            return Response(
                {'error': 'Git package versions are determined by the selected Git ref.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        
        try:
            from backend.core.pypi_client import PyPIClient
            
            pypi_client = PyPIClient()
            # Use python_name if available, otherwise fall back to name
            package_name = package.python_name or package.name
            versions = pypi_client.get_package_versions(package_name)
            
            if versions:
                return Response({
                    'package': package_name,
                    'versions': versions,
                    'current_version': package.version
                })
            else:
                return Response(
                    {'error': f'No versions found for {package_name}'},
                    status=status.HTTP_404_NOT_FOUND
                )
        except Exception as e:
            logger.exception(f"Error fetching versions for {package.python_name or package.name}")
            return Response(
                {'error': str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
    
    @action(detail=True, methods=['patch'], url_path='change-version')
    def change_version(self, request, pk=None):
        """
        Change the version of a package
        
        PATCH /api/packages/{id}/change-version/
        Body: { "version": "1.2.3" }
        """
        package = self.get_object()
        new_version = request.data.get('version')
        
        if not new_version:
            return Response(
                {'error': 'Version is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        old_version = package.version

        if new_version == old_version:
            return Response({
                'message': f'Package is already at version {new_version}',
                'package': PackageListSerializer(package).data
            })

        cleanup, invalidated = self._change_version(package, new_version)
        
        # Trigger spec file regeneration with new version
        from backend.apps.packages.tasks import generate_spec_file_task
        from backend.apps.projects.tasks import resolve_dependencies_task
        
        generate_spec_file_task.delay(package.id, force=True)
        
        # Recalculate dependencies only for this package
        resolve_dependencies_task.delay(package.project.id)
        
        logger.info(
            f"Changed version of {package.name} from {old_version} to {new_version}; "
            f"cleanup={cleanup}"
        )
        
        return Response({
            'message': f'Version changed from {old_version} to {new_version}',
            'cleanup': cleanup,
            'invalidated_dependents': invalidated,
            'package': PackageListSerializer(package).data
        })

    @action(detail=True, methods=['patch'], url_path='set-autofix')
    def set_autofix(self, request, pk=None):
        """
        Activate or deactivate automatic fixing for a package.

        PATCH /api/packages/{id}/set-autofix/
        Body: { "enabled": true|false }
        """
        package = self.get_object()
        enabled = request.data.get('enabled')
        if not isinstance(enabled, bool):
            return Response(
                {'error': '"enabled" must be a boolean'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        package.autofix_enabled = enabled
        package.save(update_fields=['autofix_enabled'])

        from backend.apps.packages.tasks import log_package
        log_package(
            package.id, 'info',
            'Autofixing activated' if enabled else 'Autofixing deactivated (manual fixing)',
        )

        return Response({
            'message': 'Autofixing activated' if enabled else 'Autofixing deactivated',
            'autofix_enabled': package.autofix_enabled,
        })
    
    @action(detail=True, methods=['patch'], url_path='change-build-system')
    def change_build_system(self, request, pk=None):
        """
        Change the stored build system for a package (user override).

        PATCH /api/packages/{id}/change-build-system/
        Body: { "build_system": "poetry" }
        """
        from backend.apps.packages.models import Package
        package = self.get_object()
        build_system = request.data.get('build_system')

        if not build_system:
            return Response(
                {'error': 'build_system is required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        valid_choices = [c[0] for c in Package.BuildSystem.choices]
        if build_system not in valid_choices:
            return Response(
                {'error': f'Invalid build_system. Valid choices: {valid_choices}'},
                status=status.HTTP_400_BAD_REQUEST
            )

        old_build_system = package.build_system
        package.build_system = build_system
        package.save(update_fields=['build_system'])

        logger.info(f"Changed build system of {package.name} from {old_build_system} to {build_system}")

        # Auto-regenerate the spec so it picks up the new build system macros
        generate_spec_file_task.delay(package.id, force=True)

        return Response({
            'message': f'Build system updated to {build_system}. Spec file is being regenerated.',
            'package_id': package.id,
            'build_system': build_system,
        })
    
    @action(detail=True, methods=['get'], url_path='download-rpm')
    def download_rpm(self, request, pk=None):
        """
        Download the RPM file for this package
        
        GET /api/packages/{id}/download-rpm/
        """
        package = self.get_object()
        
        if not package.rpm_path:
            raise Http404("RPM file not available for this package")
        
        if not os.path.exists(package.rpm_path):
            raise Http404("RPM file not found on server")
        
        response = FileResponse(open(package.rpm_path, 'rb'), as_attachment=True)
        response['Content-Disposition'] = f'attachment; filename="{os.path.basename(package.rpm_path)}"'
        return response
    
    @action(detail=True, methods=['get'], url_path='download-srpm')
    def download_srpm(self, request, pk=None):
        """
        Download the SRPM file for this package
        
        GET /api/packages/{id}/download-srpm/
        """
        package = self.get_object()
        
        if not package.srpm_path:
            raise Http404("SRPM file not available for this package")
        
        if not os.path.exists(package.srpm_path):
            raise Http404("SRPM file not found on server")
        
        response = FileResponse(open(package.srpm_path, 'rb'), as_attachment=True)
        response['Content-Disposition'] = f'attachment; filename="{os.path.basename(package.srpm_path)}"'
        return response


class PackageBuildViewSet(viewsets.ReadOnlyModelViewSet):
    """
    ReadOnly ViewSet for PackageBuild model
    
    Builds are created by the build system, not directly via API
    """
    
    permission_classes = [IsAuthenticated]
    serializer_class = PackageBuildSerializer
    filter_backends = [DjangoFilterBackend, filters.OrderingFilter]
    filterset_fields = ['package', 'rhel_version', 'status']
    ordering_fields = ['built_at']
    ordering = ['-built_at']
    
    def get_queryset(self):
        """Get builds for packages accessible by user"""
        user = self.request.user
        
        if user.is_staff:
            return PackageBuild.objects.all()
        
        return PackageBuild.objects.filter(
            package__project__owner=user
        ) | PackageBuild.objects.filter(
            package__project__collaborators__user=user
        ).distinct()
    
    @action(detail=True, methods=['get'], url_path='download-rpm')
    def download_rpm(self, request, pk=None):
        """
        Download the RPM file for this build
        
        GET /api/builds/{id}/download-rpm/
        """
        build = self.get_object()
        
        if not build.rpm_path:
            raise Http404("RPM file not available for this build")
        
        if not os.path.exists(build.rpm_path):
            raise Http404("RPM file not found on server")
        
        response = FileResponse(open(build.rpm_path, 'rb'), as_attachment=True)
        response['Content-Disposition'] = f'attachment; filename="{os.path.basename(build.rpm_path)}"'
        return response
    
    @action(detail=True, methods=['get'], url_path='download-srpm')
    def download_srpm(self, request, pk=None):
        """
        Download the SRPM file for this build
        
        GET /api/builds/{id}/download-srpm/
        """
        build = self.get_object()
        
        if not build.srpm_path:
            raise Http404("SRPM file not available for this build")
        
        if not os.path.exists(build.srpm_path):
            raise Http404("SRPM file not found on server")
        
        response = FileResponse(open(build.srpm_path, 'rb'), as_attachment=True)
        response['Content-Disposition'] = f'attachment; filename="{os.path.basename(build.srpm_path)}"'
        return response
