"""
ViewSets for Projects app
"""
import logging
import subprocess
from rest_framework import viewsets, status, filters, serializers
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from django_filters.rest_framework import DjangoFilterBackend
from django.shortcuts import get_object_or_404
from django.db import models, transaction

logger = logging.getLogger(__name__)

from backend.apps.core.models import Credential
from backend.core.git_auth import url_problem
from backend.apps.projects.models import (
    Project, ProjectBranch, ProjectBuildConfig, ProjectCollaborator
)
from backend.apps.projects.serializers import (
    ProjectListSerializer, ProjectDetailSerializer,
    ProjectCreateSerializer, ProjectUpdateSerializer,
    ProjectBranchSerializer, ProjectBuildConfigSerializer,
    ProjectCollaboratorSerializer
)
from backend.apps.projects.tasks import (
    clone_project_task, analyze_requirements_task,
    resolve_dependencies_task
)
from backend.apps.packages.tasks import (
    generate_all_spec_files_task, check_package_updates_task
)


class ApplyDependencyCycleFixSerializer(serializers.Serializer):
    package_id = serializers.IntegerField(min_value=1)
    revision_id = serializers.IntegerField(min_value=1)
    fix_id = serializers.CharField(max_length=100)


class DependencyCleanupSerializer(serializers.Serializer):
    package_ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1), allow_empty=False,
    )
    decision = serializers.ChoiceField(choices=('keep', 'remove'))


class BulkDistributionConversionSerializer(serializers.Serializer):
    package_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), allow_empty=False)
    confirm = serializers.BooleanField()
    cancel_build_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), default=list)

    def validate_confirm(self, value):
        if not value:
            raise serializers.ValidationError('Confirmation is required.')
        return value

    def validate_package_ids(self, value):
        if len(set(value)) != len(value):
            raise serializers.ValidationError('Package IDs must be unique.')
        return value


class ProjectViewSet(viewsets.ModelViewSet):
    """
    ViewSet for Project model
    
    list: Get all projects accessible by user
    create: Create a new project (triggers git clone)
    retrieve: Get project details
    update: Update project (triggers sync if git ref changed)
    destroy: Delete project
    
    Custom actions:
    - sync: Trigger git sync
    - analyze: Analyze requirements.txt
    - resolve_dependencies: Resolve package dependencies
    - generate_specs: Generate spec files for all packages
    - check_updates: Check for package updates
    - branches: List available branches
    - collaborators: Manage project collaborators
    """
    
    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['status', 'owner', 'build_version']
    search_fields = ['name', 'description', 'git_url']
    ordering_fields = ['name', 'created_at', 'updated_at', 'last_build_at']
    ordering = ['-created_at']
    
    def get_queryset(self):
        """Get projects accessible by current user"""
        user = self.request.user
        
        # Admin can see all projects
        if user.is_staff:
            return Project.objects.all()
        
        # Users see their own projects and projects they collaborate on
        return Project.objects.filter(
            models.Q(owner=user) | models.Q(collaborators__user=user)
        ).distinct()
    
    def get_serializer_class(self):
        """Return appropriate serializer based on action"""
        if self.action == 'list':
            return ProjectListSerializer
        elif self.action == 'create':
            return ProjectCreateSerializer
        elif self.action in ['update', 'partial_update']:
            return ProjectUpdateSerializer
        else:
            return ProjectDetailSerializer
    
    @action(detail=True, methods=['post'])
    def sync(self, request, pk=None):
        """
        Trigger git sync for project
        
        POST /api/projects/{id}/sync/
        """
        project = self.get_object()
        
        if project.status in ['cloning', 'analyzing']:
            return Response(
                {'detail': 'Project is already being synced'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Trigger clone/update task
        clone_project_task.delay(project.id)
        
        return Response({
            'detail': 'Sync triggered',
            'project_id': project.id,
            'status': 'pending'
        })

    @action(detail=True, methods=['post'], url_path='source-review')
    def start_source_review(self, request, pk=None):
        from uuid import uuid4
        from django.core.cache import cache
        from backend.apps.projects.source_update import SOURCE_REVIEW_TTL, source_review_cache_key
        from backend.apps.projects.tasks import prepare_source_review_task

        project = self.get_object()
        if project.source_update_graph_pending:
            return Response({
                'detail': 'Wait for the previous source update dependency resolution to finish.',
            }, status=status.HTTP_409_CONFLICT)
        if project.status in ('cloning', 'analyzing'):
            return Response({'detail': 'Wait for project analysis to finish.'}, status=status.HTTP_409_CONFLICT)
        review_id = str(uuid4())
        key = source_review_cache_key(project.pk, request.user.pk, review_id)
        cache.set(key, {'status': 'pending'}, SOURCE_REVIEW_TTL)
        try:
            prepare_source_review_task.delay(project.pk, request.user.pk, review_id)
        except Exception:
            cache.delete(key)
            raise
        return Response({'review_id': review_id, 'status': 'pending'}, status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['get'], url_path=r'source-review/(?P<review_id>[0-9a-f-]{36})')
    def source_review(self, request, pk=None, review_id=None):
        from django.core.cache import cache
        from backend.apps.projects.source_update import (
            SOURCE_REVIEW_TTL, source_review_apply_lock_key, source_review_cache_key, source_review_fingerprint,
        )

        project = self.get_object()
        review = cache.get(source_review_cache_key(project.pk, request.user.pk, review_id))
        if review is None:
            return Response({'detail': 'Source review not found or expired.'}, status=status.HTTP_404_NOT_FOUND)
        if review['status'] == 'applying':
            from backend.reqpm.celery import app as celery_app

            if celery_app.AsyncResult(review['task_id']).state in ('FAILURE', 'REVOKED'):
                key = source_review_cache_key(project.pk, request.user.pk, review_id)
                review = cache.get(key)
                if review and review['status'] == 'applying':
                    review = {
                        'status': 'failed',
                        'detail': 'The update worker stopped. Package state may have changed; check the worker logs.',
                    }
                    cache.set(key, review, SOURCE_REVIEW_TTL)
                elif not review:
                    return Response({'detail': 'Source review not found or expired.'}, status=status.HTTP_404_NOT_FOUND)
                lock_key = source_review_apply_lock_key(project.pk)
                if cache.get(lock_key) == review_id:
                    cache.delete(lock_key)
        if review['status'] == 'ready' and review['review']['fingerprint'] != source_review_fingerprint(project):
            return Response({
                'status': 'stale', 'detail': 'The project changed after this review was prepared; start a new review.',
            }, status=status.HTTP_409_CONFLICT)
        return Response({key: value for key, value in review.items() if key != 'trusted_review'})

    @action(detail=True, methods=['post'], url_path=r'source-review/(?P<review_id>[0-9a-f-]{36})/apply')
    def apply_source_review(self, request, pk=None, review_id=None):
        from collections.abc import Mapping
        from uuid import uuid4
        from django.core.cache import cache
        from backend.apps.projects.source_update import (
            SOURCE_REVIEW_APPLY_TTL, SOURCE_REVIEW_TTL, SourceUpdateError,
            source_review_apply_lock_key, source_review_cache_key,
            source_review_fingerprint,
        )
        from backend.apps.projects.tasks import apply_source_review_task

        project = self.get_object()
        key = source_review_cache_key(project.pk, request.user.pk, review_id)
        state = cache.get(key)
        if not state:
            return Response({'detail': 'Source review not found or expired.'}, status=status.HTTP_404_NOT_FOUND)
        if state['status'] != 'ready':
            return Response({'detail': 'Source review is not ready to apply.'}, status=status.HTTP_409_CONFLICT)
        review = state['review']
        if not review.get('distribution_review_complete'):
            return Response({'detail': 'Distribution compatibility review is not complete.'},
                            status=status.HTTP_409_CONFLICT)
        trusted_review = state.get('trusted_review')
        if not trusted_review:
            return Response({'detail': 'Source review data expired; start a new review.'},
                            status=status.HTTP_409_CONFLICT)
        if not isinstance(request.data, Mapping) or set(request.data) != {'decisions', 'providers'}:
            return Response({'detail': 'Provide reviewed package decisions and provider choices.'},
                            status=status.HTTP_400_BAD_REQUEST)
        decisions = request.data['decisions']
        provider_choices = request.data['providers']
        names = [change['name'] for change in review['changes']]
        if not isinstance(decisions, dict) or set(decisions) != set(names) or any(
            not isinstance(value, bool) for value in decisions.values()
        ):
            return Response({'detail': 'Provide one true or false decision for each reviewed package.'},
                            status=status.HTTP_400_BAD_REQUEST)
        expected_choices = {
            change['name'] for change in review['changes']
            if decisions[change['name']] and change.get('kind') != 'remove'
        }
        if not isinstance(provider_choices, dict) or set(provider_choices) != expected_choices:
            return Response({
                'detail': 'Choose a local build or reviewed distribution provider for each accepted package.',
            }, status=status.HTTP_400_BAD_REQUEST)
        try:
            from backend.apps.projects.source_update import reviewed_rpm_selections
            reviewed_rpm_selections(project, trusted_review, decisions, provider_choices)
        except SourceUpdateError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        if review['fingerprint'] != source_review_fingerprint(project):
            return Response({'detail': 'The project changed; start a new review.'}, status=status.HTTP_409_CONFLICT)
        lock_key = source_review_apply_lock_key(project.pk)
        if not cache.add(lock_key, review_id, SOURCE_REVIEW_APPLY_TTL):
            return Response({'detail': 'A source update is already applying.'}, status=status.HTTP_409_CONFLICT)
        task_id = str(uuid4())
        cache.set(key, {
            'status': 'applying', 'review': review, 'trusted_review': trusted_review, 'task_id': task_id,
        }, SOURCE_REVIEW_APPLY_TTL)
        try:
            apply_source_review_task.apply_async(
                args=[project.pk, request.user.pk, review_id, decisions, provider_choices],
                task_id=task_id,
            )
        except Exception:
            # Publishing can fail after the broker has accepted the task.
            logger.exception('Could not confirm source review task submission for project %s', project.pk)
            return Response({
                'status': 'applying',
                'detail': 'Could not confirm task submission. Check this review before trying again; '
                          'the update may still run.',
            }, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response({'status': 'applying'}, status=status.HTTP_202_ACCEPTED)
    
    @action(detail=True, methods=['post'])
    def analyze(self, request, pk=None):
        """
        Analyze requirements.txt for project
        
        POST /api/projects/{id}/analyze/
        """
        project = self.get_object()
        
        if project.status != 'ready':
            return Response(
                {'detail': 'Project must be in ready state'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Trigger analysis task
        analyze_requirements_task.delay(project.id)
        
        return Response({
            'detail': 'Analysis triggered',
            'project_id': project.id
        })
    
    @action(detail=True, methods=['post'])
    def resolve_dependencies(self, request, pk=None):
        """
        Resolve package dependencies
        
        POST /api/projects/{id}/resolve_dependencies/
        """
        project = self.get_object()
        
        # Trigger dependency resolution
        resolve_dependencies_task.delay(project.id)
        
        return Response({
            'detail': 'Dependency resolution triggered',
            'project_id': project.id
        })
    
    @action(detail=True, methods=['post'])
    def generate_specs(self, request, pk=None):
        """
        Generate spec files for all packages
        
        POST /api/projects/{id}/generate_specs/
        """
        project = self.get_object()
        
        # Trigger spec generation
        generate_all_spec_files_task.delay(project.id)
        
        return Response({
            'detail': 'Spec file generation triggered',
            'project_id': project.id
        })
    
    @action(detail=True, methods=['post'], url_path='regenerate-failed-specs')
    def regenerate_failed_specs(self, request, pk=None):
        """
        Regenerate spec files only for packages with failed builds
        
        POST /api/projects/{id}/regenerate-failed-specs/
        """
        from backend.apps.packages.tasks import generate_spec_file_task
        from backend.apps.projects.tasks import log_project
        
        project = self.get_object()
        
        # Get all packages with failed builds
        failed_packages = project.packages.exclude_releases().filter(build_status='failed')
        
        if not failed_packages.exists():
            return Response({
                'detail': 'No failed packages found',
                'count': 0
            }, status=status.HTTP_400_BAD_REQUEST)
        
        count = failed_packages.count()
        
        # Trigger spec regeneration for each failed package
        for package in failed_packages:
            generate_spec_file_task.delay(package.id, force=True)
        
        log_project(project.id, 'info', f"Regenerating specs for {count} failed package(s)")
        
        return Response({
            'detail': f'Spec regeneration triggered for {count} failed package(s)',
            'project_id': project.id,
            'count': count
        })
    
    @action(detail=True, methods=['post'])
    def check_updates(self, request, pk=None):
        """
        Check for package updates
        
        POST /api/projects/{id}/check_updates/
        """
        project = self.get_object()
        
        # Trigger update check
        result = check_package_updates_task.delay(project.id)
        
        return Response({
            'detail': 'Update check triggered',
            'project_id': project.id,
            'task_id': result.id
        })
    
    @action(detail=True, methods=['get'])
    def branches(self, request, pk=None):
        """
        List available branches for project
        
        GET /api/projects/{id}/branches/
        """
        project = self.get_object()
        branches = project.branches.all()
        serializer = ProjectBranchSerializer(branches, many=True)
        
        return Response(serializer.data)
    
    @action(detail=True, methods=['get', 'post'])
    def collaborators(self, request, pk=None):
        """
        Manage project collaborators
        
        GET /api/projects/{id}/collaborators/ - List collaborators
        POST /api/projects/{id}/collaborators/ - Add collaborator
        """
        project = self.get_object()
        
        # Check if user is owner or admin
        if project.owner != request.user and not request.user.is_staff:
            return Response(
                {'detail': 'Only project owner can manage collaborators'},
                status=status.HTTP_403_FORBIDDEN
            )
        
        if request.method == 'GET':
            collaborators = project.collaborators.all()
            serializer = ProjectCollaboratorSerializer(collaborators, many=True)
            return Response(serializer.data)
        
        elif request.method == 'POST':
            serializer = ProjectCollaboratorSerializer(data=request.data)
            if serializer.is_valid():
                serializer.save(
                    project=project,
                    added_by=request.user
                )
                return Response(serializer.data, status=status.HTTP_201_CREATED)
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    @action(detail=True, methods=['delete'], url_path='collaborators/(?P<collaborator_id>[^/.]+)')
    def remove_collaborator(self, request, pk=None, collaborator_id=None):
        """
        Remove a collaborator
        
        DELETE /api/projects/{id}/collaborators/{collaborator_id}/
        """
        project = self.get_object()
        
        # Check if user is owner or admin
        if project.owner != request.user and not request.user.is_staff:
            return Response(
                {'detail': 'Only project owner can manage collaborators'},
                status=status.HTTP_403_FORBIDDEN
            )
        
        collaborator = get_object_or_404(
            ProjectCollaborator,
            id=collaborator_id,
            project=project
        )
        collaborator.delete()
        
        return Response(status=status.HTTP_204_NO_CONTENT)
    
    @action(detail=True, methods=['get'])
    def logs(self, request, pk=None):
        """
        Get project logs
        
        GET /api/projects/{id}/logs/?since={timestamp}
        """
        from backend.apps.projects.models import ProjectLog
        
        project = self.get_object()
        
        # Get logs, optionally filtered by timestamp
        queryset = project.logs.all()
        
        # Filter by timestamp if provided
        since = request.query_params.get('since')
        if since:
            try:
                from django.utils.dateparse import parse_datetime
                since_dt = parse_datetime(since)
                if since_dt:
                    queryset = queryset.filter(timestamp__gt=since_dt)
            except (ValueError, TypeError):
                pass
        
        # Limit to last 500 logs
        queryset = queryset[:500]
        
        logs = [{
            'id': log.id,
            'level': log.level,
            'message': log.message,
            'timestamp': log.timestamp.isoformat()
        } for log in queryset]
        
        return Response({'logs': logs})
    
    @action(detail=True, methods=['get'])
    def packages(self, request, pk=None):
        """
        Get packages for a project - returns direct and transitive dependencies separately
        
        GET /api/projects/{id}/packages/
        """
        from django.core.cache import cache
        from backend.apps.packages.models import Package
        from backend.apps.packages.list_cache import (
            LIST_CACHE_SECONDS, package_list_cache_key, package_list_queryset,
        )
        from backend.apps.packages.serializers import PackageListSerializer
        
        project = self.get_object()
        key = package_list_cache_key(project.pk)
        data = cache.get(key)
        if data is not None:
            return Response(data)
        base_queryset = package_list_queryset(
            Package.objects.filter(project=project).exclude_releases(),
        ).order_by('name')
        
        # Get direct and transitive dependencies separately
        direct_packages = base_queryset.filter(is_direct_dependency=True)
        transitive_packages = base_queryset.filter(is_direct_dependency=False)
        
        # Serialize both lists
        direct_serializer = PackageListSerializer(direct_packages, many=True)
        transitive_serializer = PackageListSerializer(transitive_packages, many=True)
        
        # Combine for total count and backward compatibility
        all_packages = list(direct_serializer.data) + list(transitive_serializer.data)
        
        data = {
            'packages': all_packages,
            'direct_dependencies': direct_serializer.data,
            'transitive_dependencies': transitive_serializer.data,
            'count': len(all_packages),
            'direct_count': len(direct_serializer.data),
            'transitive_count': len(transitive_serializer.data),
        }
        cache.set(key, data, timeout=LIST_CACHE_SECONDS)
        return Response(data)

    @action(detail=True, methods=['get'], url_path='dependency-cycles')
    def dependency_cycles(self, request, pk=None):
        from backend.apps.projects.dependency_cycles import project_dependency_cycles

        return Response({'cycles': project_dependency_cycles(self.get_object())})

    @action(detail=True, methods=['get', 'post'], url_path='unused-dependencies')
    def unused_dependencies(self, request, pk=None):
        project = self.get_object()
        if request.method == 'POST':
            from backend.apps.projects.tasks import scan_unused_dependencies_task
            scan_unused_dependencies_task.delay(project.pk)
            return Response({'detail': 'Unused dependency scan queued.'}, status=status.HTTP_202_ACCEPTED)
        candidates = project.packages.filter(cleanup_candidate=True).order_by('name')
        return Response({
            'packages': list(candidates.values('id', 'name', 'version', 'build_status')),
            'cleanups': list(project.dependency_cleanups.order_by('-created_at').values(
                'id', 'package_ids', 'status', 'detail', 'removed_names',
            )[:10]),
        })

    @action(detail=True, methods=['get', 'post'], url_path='refresh-distribution-availability')
    def refresh_distribution_availability(self, request, pk=None):
        from uuid import uuid4
        from backend.reqpm.celery import app as celery_app
        from backend.apps.projects.tasks import refresh_distribution_availability_task
        project = self.get_object()

        def task_state(current):
            return celery_app.AsyncResult(current.distribution_refresh_task_id).state if current.distribution_refresh_task_id else 'IDLE'

        if request.method == 'GET':
            return Response({'status': task_state(project)})

        with transaction.atomic():
            project = Project.objects.select_for_update().get(pk=project.pk)
            current = task_state(project)
            if current not in ('IDLE', 'SUCCESS', 'FAILURE', 'REVOKED'):
                return Response({'detail': 'Distribution availability refresh is already in progress.', 'status': current},
                                status=status.HTTP_409_CONFLICT)
            task_id = str(uuid4())
            project.distribution_refresh_task_id = task_id
            project.save(update_fields=['distribution_refresh_task_id'])
            refresh_distribution_availability_task.apply_async(args=[project.pk], kwargs={'force': True}, task_id=task_id)
        return Response({'detail': 'Distribution availability refresh queued.', 'status': 'PENDING'},
                        status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['post'], url_path='use-distribution-packages')
    def use_distribution_packages(self, request, pk=None):
        from graphlib import CycleError, TopologicalSorter
        from backend.apps.packages.distribution_conversion import (
            DistributionBuildConflict, DistributionConversionError, convert_distribution,
            notify_distribution_conversion, reschedule_distribution_builds,
        )
        from backend.apps.packages.models import Package
        from backend.apps.packages.tasks import trigger_waiting_builds
        from backend.apps.packages.version_invalidation import dependent_packages, lock_project_builds

        project = self.get_object()
        serializer = BulkDistributionConversionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        package_ids = serializer.validated_data['package_ids']
        cancel_build_ids = set(serializer.validated_data['cancel_build_ids'])
        packages = {
            package.pk: package for package in project.packages.exclude_releases().filter(pk__in=package_ids)
        }
        if len(packages) != len(package_ids):
            return Response({'detail': 'Every package must belong to this project.'}, status=status.HTTP_400_BAD_REQUEST)

        converted = []
        failed = []
        rebuild_ids = set()
        dependencies = {package_id: set() for package_id in package_ids}
        for package in packages.values():
            dependencies[package.pk].update(
                package.dependencies.filter(depends_on_id__in=package_ids).exclude(
                    depends_on_id=package.pk,
                ).values_list('depends_on_id', flat=True),
            )
        try:
            ordered_ids = TopologicalSorter(dependencies).static_order()
            ordered_ids = list(ordered_ids)
        except CycleError:
            return Response(
                {'detail': 'Selected distribution packages have a dependency cycle; convert them individually.'},
                status=status.HTTP_409_CONFLICT,
            )
        for package_id in ordered_ids:
            package = packages[package_id]
            provider = next(
                (item for item in package.distribution_providers if item.get('compatible') is True),
                None,
            )
            if not provider:
                failed.append({'id': package_id, 'name': package.name, 'detail': 'No verified compatible provider.'})
                continue
            try:
                with lock_project_builds(project.pk):
                    affected_ids = {
                        package.pk, *(item.pk for item in dependent_packages(package) if not item.distribution_selection),
                    }
                    approved_ids = cancel_build_ids & affected_ids
                    package, changed, errors = convert_distribution(
                        package_id, provider=provider, user=request.user, cancel_build_ids=approved_ids,
                    )
            except DistributionBuildConflict as exc:
                failed.append({
                    'id': package_id, 'name': package.name, 'detail': str(exc),
                    'code': 'affected_builds_active', 'affected_builds': exc.affected_builds,
                })
                continue
            except (DistributionConversionError, Package.DoesNotExist) as exc:
                failed.append({'id': package_id, 'name': package.name, 'detail': str(exc)})
                continue
            notify_distribution_conversion(package, changed)
            if errors:
                failed.append({'id': package_id, 'name': package.name, 'detail': '; '.join(errors)})
                continue
            converted.append({'id': package_id, 'name': package.name})
            rebuild_ids.update(approved_ids & set(changed))

        queued = reschedule_distribution_builds(rebuild_ids)
        if converted:
            trigger_waiting_builds(converted[0]['id'])
        return Response({'converted': converted, 'failed': failed, 'rebuild_queued': queued})

    @action(detail=True, methods=['post'], url_path='review-unused-dependencies')
    def review_unused_dependencies(self, request, pk=None):
        from backend.apps.packages.models import Package
        from backend.apps.packages.version_invalidation import lock_project_builds
        from backend.apps.projects.cleanup_review import (
            process_dependency_cleanup, unused_dependency_ids, unused_dependent_closure,
        )
        from backend.apps.projects.models import DependencyCleanupRequest
        from backend.apps.projects.tasks import scan_unused_dependencies_task

        serializer = DependencyCleanupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        project = self.get_object()
        ids = set(serializer.validated_data['package_ids'])
        decision = serializer.validated_data['decision']
        with lock_project_builds(project.pk):
            project.refresh_from_db()
            if project.status in ('cloning', 'analyzing'):
                return Response({'detail': 'Wait for project analysis to finish.'}, status=409)
            candidates = unused_dependency_ids(project)
            if not ids.issubset(candidates):
                return Response({'detail': 'The dependency graph changed; rescan before reviewing.'}, status=409)
            if decision == 'remove':
                try:
                    ids = unused_dependent_closure(ids, candidates)
                except ValueError as exc:
                    return Response({'detail': str(exc)}, status=409)
            if decision == 'keep':
                Package.objects.filter(pk__in=ids).update(cleanup_keep=True, cleanup_candidate=False)
                remaining = unused_dependency_ids(project)
                Package.objects.filter(project=project, cleanup_candidate=True).exclude(
                    pk__in=remaining,
                ).update(cleanup_candidate=False)
            else:
                overlapping = next((
                    item for item in project.dependency_cleanups.filter(status='pending')
                    if ids.intersection(item.package_ids)
                ), None)
                if overlapping:
                    cleanup = overlapping
                    cleanup.package_ids = sorted(ids.union(cleanup.package_ids))
                    cleanup.save(update_fields=['package_ids'])
                else:
                    cleanup = DependencyCleanupRequest.objects.create(
                        project=project, package_ids=sorted(ids),
                        detail='Waiting for safe package removal.',
                    )
            transaction.on_commit(lambda: scan_unused_dependencies_task.delay(project.pk))
        if decision == 'keep':
            return Response({'detail': f'{len(ids)} package(s) kept.'})
        cleanup = process_dependency_cleanup(cleanup.pk)
        return Response({
            'detail': cleanup.detail,
            'cleanup_id': cleanup.pk,
            'deferred': cleanup.status == 'pending',
        }, status=202 if cleanup.status == 'pending' else (500 if cleanup.status == 'failed' else 200))

    @action(detail=True, methods=['post'], url_path='apply-dependency-cycle-fix')
    def apply_dependency_cycle_fix(self, request, pk=None):
        from backend.apps.packages.artifact_cleanup import (
            reset_package_build_state, wipe_package_build_artifacts_for_rebuild,
        )
        from backend.apps.packages.models import Package, PackageDependency, SpecFileRevision
        from backend.apps.packages.tasks import (
            build_single_package_task, log_package, mark_dependents_waiting_for_rebuild,
            send_package_update,
        )
        from backend.apps.projects.dependency_cycles import (
            SBOM_FLIT_FIX, _patched_spec, project_dependency_cycles,
        )

        project = self.get_object()
        serializer = ApplyDependencyCycleFixSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        with transaction.atomic():
            package = get_object_or_404(
                Package.objects.select_for_update().exclude_releases(),
                project=project, pk=data['package_id'],
            )
            if package.build_status in {'building', 'fixing', 'pending'}:
                return Response(
                    {'detail': 'The package is already building or queued.'},
                    status=status.HTTP_409_CONFLICT,
                )
            suggestions = (
                suggestion
                for cycle in project_dependency_cycles(project)
                for suggestion in cycle['suggestions']
            )
            suggestion = next((
                item for item in suggestions
                if item['package_id'] == package.pk and item['revision_id'] == data['revision_id']
                and item['id'] == data['fix_id']
            ), None)
            if not suggestion or suggestion['id'] != SBOM_FLIT_FIX:
                return Response(
                    {'detail': 'The cycle or suggestion has changed. Refresh and review it again.'},
                    status=status.HTTP_409_CONFLICT,
                )
            revision = package.spec_revisions.get(pk=suggestion['revision_id'])
            new_spec = _patched_spec(revision.content)
            if not new_spec:
                return Response({'detail': 'The spec cannot be patched.'}, status=status.HTTP_409_CONFLICT)
            new_revision = SpecFileRevision.objects.create(
                package=package, content=new_spec,
                commit_message='Bootstrap python-sbom-backend with Flit to break dependency cycle',
                created_by=request.user,
            )
            PackageDependency.objects.filter(
                package=package, depends_on_id=suggestion['dependency_id'], dependency_type='build',
            ).delete()
            flit_relation, created = PackageDependency.objects.get_or_create(
                package=package, depends_on_id=suggestion['flit_package_id'],
                defaults={'dependency_type': 'build'},
            )
            if not created and flit_relation.dependency_type == 'runtime':
                flit_relation.dependency_type = 'both'
                flit_relation.save(update_fields=['dependency_type'])

            cleanup = wipe_package_build_artifacts_for_rebuild(
                package, reason='dependency-cycle-fix', keep_builds=True)
            reset_package_build_state(package)
            mark_dependents_waiting_for_rebuild(package.pk, reason='dependency cycle fix rebuild')
            package.build_status = 'pending'
            package.save(update_fields=['build_status'])
            log_package(package.pk, 'info', 'Applied dependency cycle fix: build with Flit')
            send_package_update(package.pk)
            transaction.on_commit(lambda: build_single_package_task.delay(package.pk))
        return Response({
            'detail': 'Cycle fix applied and rebuild queued.',
            'package_id': package.pk,
            'revision_id': new_revision.pk,
            'cleanup': cleanup,
        })
    
    @action(detail=True, methods=['post'], url_path='fetch-all-sources')
    def fetch_all_sources(self, request, pk=None):
        """
        Trigger source fetching for all packages with spec files
        
        POST /api/projects/{id}/fetch-all-sources/
        """
        from backend.apps.packages.models import Package, SpecFileRevision
        from backend.apps.packages.tasks import fetch_package_source_task
        
        project = self.get_object()
        
        # Only fetch packages that have a spec and do not already have sources.
        # Use Exists subquery instead of annotate+filter to avoid
        # 'Cannot combine a unique query with a non-unique query' error
        packages_with_specs = Package.objects.filter(
            project=project,
            id__in=SpecFileRevision.objects.values('package_id').distinct()
        ).exclude_releases()

        packages_to_fetch = [
            package for package in packages_with_specs
            if not package.source_fetched and not package.source_update_spec_pending
        ]

        # Trigger source fetching only for missing sources.
        for package in packages_to_fetch:
            fetch_package_source_task.delay(package.id)

        package_ids = [package.id for package in packages_to_fetch]
        missing_spec_count = (
            Package.objects.filter(project=project).exclude_releases()
            .exclude(id__in=SpecFileRevision.objects.values('package_id'))
            .count()
        )
        count = len(package_ids)
        logger.info(f"Triggered source fetching for {count} packages in project {project.id}")
        
        return Response({
            'message': f'Started fetching sources for {count} packages',
            'count': count,
            'package_ids': package_ids,
            'missing_spec_count': missing_spec_count,
            'pending_updated_spec_count': packages_with_specs.filter(source_update_spec_pending=True).count(),
        })
    
    def _get_all_transitive_dependencies(self, packages):
        """
        Recursively collect all transitive dependencies of the given packages.
        Returns a set of Package objects including the original packages.
        """
        from backend.apps.packages.models import Package
        
        all_packages = set(packages)
        to_process = list(packages)
        processed = set()
        
        while to_process:
            package = to_process.pop(0)
            if package.id in processed:
                continue
            processed.add(package.id)
            
            # Get all packages this package depends on
            dependencies = Package.objects.filter(
                id__in=package.dependencies.values_list('depends_on_id', flat=True)
            ).prefetch_related('dependencies__depends_on')
            
            for dep in dependencies:
                if dep not in all_packages:
                    all_packages.add(dep)
                    to_process.append(dep)
        
        return all_packages
    
    @action(detail=True, methods=['post'], url_path='build-all-packages')
    def build_all_packages(self, request, pk=None):
        """
        Build all packages in the project that are in 'failed' or 'not_built' state.

        Packages whose PackageDependency links are all satisfied (completed /
        not_required) are set to 'pending' and dispatched immediately.
        Packages that still have unbuilt deps are set to 'waiting_for_deps'
        without dispatching a task — trigger_waiting_builds() will dispatch
        them automatically as each dep finishes.

        This means the DB is updated before the response is returned, so the
        frontend's post-success refetch sees the correct statuses straight away.
        
        Query parameters:
        - include_transitive (bool): If true, also build all transitive dependencies.
                                     Default: true
        """
        from backend.apps.packages.tasks import build_single_package_task, send_package_update
        from backend.apps.packages.models import SpecFileRevision
        from backend.apps.projects.tasks import log_project
        from backend.apps.packages.distribution_conversion import dependency_satisfied
        from backend.apps.packages.version_invalidation import lock_project_builds
        from backend.apps.builds.remote import validate_build_target

        project = self.get_object()
        try:
            build_target = validate_build_target(request.data.get('build_target', 'auto'))
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        
        # Check if we should include transitive dependencies (default: true)
        include_transitive = request.query_params.get('include_transitive', 'true').lower() in ('true', '1', 'yes')

        packages_with_specs = project.packages.exclude_releases().filter(
            id__in=SpecFileRevision.objects.values('package_id').distinct()
        ).prefetch_related('dependencies__depends_on')

        # Get all packages that need building (failed or not_built)
        rebuild_statuses = ['failed', 'not_built']
        direct_packages = [p for p in packages_with_specs if p.source_fetched and p.build_status in rebuild_statuses]
        
        # Include transitive dependencies if requested
        if include_transitive:
            packages = list(self._get_all_transitive_dependencies(direct_packages))
            # Filter again for packages with specs and sources (some deps might not have them)
            packages = [p for p in packages if p.source_fetched and p.build_status in rebuild_statuses]
        else:
            packages = direct_packages

        if not packages:
            return Response(
                {'detail': 'No packages need rebuilding (all packages are either missing specs/sources, already built, or not in failed/not_built state)'},
                status=status.HTTP_400_BAD_REQUEST
            )

        dispatched_count = 0
        waiting_count = 0
        all_names = []

        for package in packages:
            with lock_project_builds(project.id):
                package.refresh_from_db()
                if package.distribution_selection or package.build_status not in rebuild_statuses or not package.source_fetched:
                    continue
                unbuilt_deps = [
                    dep.depends_on.name
                    for dep in package.dependencies.select_related('depends_on__project')
                    if dep.depends_on and not dependency_satisfied(dep.depends_on)
                ]
                package.archive_build_logs()
                package.build_error_message = ''
                package.build_status = 'waiting_for_deps' if unbuilt_deps else 'pending'
                package.build_target = build_target
                package.save(update_fields=[
                    'build_status', 'build_error_message', 'build_target', 'build_log', 'build_root_log', 'build_state_log',
                    'last_build_log', 'last_build_root_log', 'last_build_state_log',
                ])
            all_names.append(package.name)
            send_package_update(package.id)
            if unbuilt_deps:
                waiting_count += 1
            else:
                build_single_package_task.delay(package.id)
                dispatched_count += 1

        count = dispatched_count + waiting_count
        if not count:
            return Response({'detail': 'No packages are still eligible for rebuilding.'}, status=status.HTTP_409_CONFLICT)
        deps_msg = " (including transitive dependencies)" if include_transitive else ""
        log_project(project.id, 'info',
                    f"Build all{deps_msg}: {dispatched_count} dispatched immediately, {waiting_count} waiting for deps")
        logger.info(f"Build all{deps_msg}: {dispatched_count} dispatched, {waiting_count} waiting in project {project.id}")

        return Response({
            'message': f'Started building {count} packages{deps_msg}',
            'count': count,
            'packages': all_names,
            'include_transitive': include_transitive
        })
    
    @staticmethod
    def _own_credential(request, url):
        """The request's optional credential and why it cannot be used, if so."""
        value = request.data.get('credential')
        if not value:
            return None, ''
        credential = None
        if str(value).isdigit():
            # Your own, or one already attached to this repository in a project you work on.
            credential = Credential.objects.filter(
                models.Q(owner=request.user)
                | models.Q(projects__git_url=url, projects__collaborators__user=request.user),
                pk=value,
            ).first()
        if credential is None:
            return None, 'Unknown credential.'
        return credential, url_problem(credential.type, credential.host, url)
    
    @action(detail=False, methods=['post'])
    def fetch_branches(self, request):
        """
        Fetch branches from a Git repository URL
        
        POST /api/projects/fetch_branches/
        Body: { "repository_url": "https://github.com/user/repo.git", "credential": 1 }
        """
        from django.conf import settings
        from backend.core.git_manager import GitManager
        
        repository_url = request.data.get('repository_url')
        if not repository_url:
            return Response(
                {'detail': 'repository_url is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        credential, problem = self._own_credential(request, repository_url)
        if problem:
            return Response({'detail': problem}, status=status.HTTP_400_BAD_REQUEST)
        
        # Initialize GitManager
        git_manager = GitManager(settings.REQPM['GIT_CACHE_DIR'])
        
        # Fetch branches
        branches = git_manager.get_remote_branches(repository_url, credential=credential)
        
        if not branches:
            return Response(
                {'detail': 'Could not fetch branches. Please check the repository URL and your access permissions.'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        return Response({
            'branches': branches,
            'default': 'main' if 'main' in branches else ('master' if 'master' in branches else branches[0] if branches else 'main')
        })
    
    @action(detail=False, methods=['post'])
    def fetch_requirements_files(self, request):
        """
        Find requirements files in a Git repository
        
        POST /api/projects/fetch_requirements_files/
        Body: { 
            "repository_url": "https://github.com/user/repo.git",
            "branch": "main"  # optional
        }
        """
        from django.conf import settings
        from backend.core.git_manager import GitManager
        from git.exc import GitCommandError
        
        repository_url = request.data.get('repository_url')
        branch = request.data.get('branch')
        
        if not repository_url:
            return Response(
                {'detail': 'repository_url is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Initialize GitManager
        git_manager = GitManager(settings.REQPM['GIT_CACHE_DIR'])
        
        credential, problem = self._own_credential(request, repository_url)
        if problem:
            return Response({'detail': problem}, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            requirements_files = git_manager.discover_requirements_files(
                repository_url, branch, credential=credential)
        except GitCommandError:
            logger.exception('Requirements discovery failed for repository')
            return Response(
                {'detail': 'Could not inspect the selected repository and branch. Check the URL and branch and try again.'},
                status=status.HTTP_502_BAD_GATEWAY
            )
        
        if not requirements_files:
            return Response({
                'detail': 'No requirements files found in repository',
                'requirements_files': []
            })
        
        return Response({
            'requirements_files': requirements_files,
            'default': next(
                (path for path in ('requirements.txt', 'requirements/requirements.txt')
                 if path in requirements_files),
                requirements_files[0],
            ),
        })


class ProjectBuildConfigViewSet(viewsets.ModelViewSet):
    """ViewSet for ProjectBuildConfig model"""
    
    permission_classes = [IsAuthenticated]
    serializer_class = ProjectBuildConfigSerializer
    
    def get_queryset(self):
        """Get build configs for projects accessible by user"""
        user = self.request.user
        
        if user.is_staff:
            return ProjectBuildConfig.objects.all()
        
        return ProjectBuildConfig.objects.filter(
            project__owner=user
        ) | ProjectBuildConfig.objects.filter(
            project__collaborators__user=user
        ).distinct()
    
    def perform_create(self, serializer):
        """Set created_by to current user"""
        serializer.save(created_by=self.request.user)
