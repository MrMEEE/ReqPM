"""
ViewSets for releases
"""
import mimetypes
import shutil
from pathlib import Path
from celery.exceptions import CeleryError
from kombu.exceptions import OperationalError

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponse, HttpResponseRedirect
from django.utils.html import format_html, format_html_join
from rest_framework import filters, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from backend.apps.releases.models import Release, ReleaseTest
from backend.apps.releases.resource_templates import TemplateError, test_config
from backend.apps.releases.serializers import (
    NewVersionSerializer, ReleaseBuildSerializer, ReleaseSerializer, ReleaseTestSerializer,
    ResourceTemplatesSerializer,
)
from backend.apps.releases import tasks as release_tasks
from backend.reqpm.celery import app as celery_app

from backend.apps.releases.models import ACTIVE_BUILD_STATUSES


class ReleaseViewSet(viewsets.ModelViewSet):
    """
    Releases build an application from git into RPMs and a repository.

    Custom actions:
    - build: prepare sources and build the current version
    - new_version: bump version/ref and rebuild
    - builds: build history
    - repo_file: .repo file for the latest repository
    """

    serializer_class = ReleaseSerializer
    permission_classes = [IsAuthenticated]
    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ['name', 'description', 'git_url']
    ordering_fields = ['name', 'created_at', 'updated_at']
    ordering = ['name']

    def get_queryset(self):
        qs = Release.objects.select_related('project', 'package', 'owner')
        user = self.request.user
        if user.is_staff:
            return qs
        return qs.filter(Q(project__owner=user) | Q(project__collaborators__user=user)).distinct()

    def _sync(self, releases):
        for release in releases:
            try:
                release_tasks.sync_release_status(release)
            except Exception:
                pass

    def list(self, request, *args, **kwargs):
        self._sync(self.filter_queryset(self.get_queryset()))
        return super().list(request, *args, **kwargs)

    def retrieve(self, request, *args, **kwargs):
        self._sync([self.get_object()])
        return super().retrieve(request, *args, **kwargs)

    def perform_create(self, serializer):
        release = serializer.save(owner=self.request.user)
        release_tasks.ensure_release_package(release)

    def perform_update(self, serializer):
        release = serializer.save()
        release_tasks.ensure_release_package(release)

    def perform_destroy(self, instance):
        from backend.apps.repositories.models import Repository
        from rest_framework.exceptions import ValidationError

        if instance.tests.filter(active=True).exists():
            raise ValidationError('Stop and remove the test VM before deleting this release.')

        package = instance.package
        Repository.objects.filter(project=instance.project, name=f"release-{instance.name}").delete()
        from backend.apps.packages.artifact_paths import release_repository_root
        root = release_tasks._release_root(instance)
        repository_root = release_repository_root(instance.id)
        instance.delete()
        if package is not None:
            package.delete()
        shutil.rmtree(root, ignore_errors=True)
        if not repository_root.is_relative_to(root):
            shutil.rmtree(repository_root, ignore_errors=True)

    def _is_busy(self, release) -> bool:
        return release.status == Release.Status.PREPARING or (
            release.package is not None and release.package.build_status in ACTIVE_BUILD_STATUSES
        )

    @staticmethod
    def _queue_test(test, task_name):
        try:
            celery_app.send_task(task_name, args=[test.pk])
        except (CeleryError, OperationalError, OSError) as error:
            message = 'Unable to queue VM task. Check the worker/broker and use Stop Test to retry cleanup.'
            test.status = ReleaseTest.Status.FAILED
            test.status_message = message
            test.log += f'\n{message} ({type(error).__name__})\n'
            test.save(update_fields=['status', 'status_message', 'log'])
            raise ValidationError({'detail': message}) from error

    @action(detail=True, methods=['post'])
    def build(self, request, pk=None):
        """POST /api/releases/{id}/build/  body: {"reseed": bool}"""
        release = self.get_object()
        from backend.apps.builds.remote import validate_build_target
        try:
            build_target = validate_build_target(request.data.get('build_target', 'auto'))
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        if self._is_busy(release) or release.tests.filter(active=True).exists():
            return Response({'detail': 'A build of this release is already in progress.'},
                            status=status.HTTP_409_CONFLICT)
        options = {'reseed': bool(request.data.get('reseed', False))}
        if build_target != 'auto':
            options['build_target'] = build_target
        release.status = Release.Status.PREPARING
        release.status_message = ''
        release.save(update_fields=['status', 'status_message', 'updated_at'])
        release_tasks.start_release_build_task.delay(release.id, **options)
        return Response({'detail': 'Release build queued', 'status': release.status},
                        status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['post'])
    def update_spec(self, request, pk=None):
        """POST /api/releases/{id}/update_spec/  body: {"fresh": bool}"""
        release = self.get_object()
        if self._is_busy(release):
            return Response({'detail': 'A build of this release is already in progress.'},
                            status=status.HTTP_409_CONFLICT)
        previous = (release.status, release.status_message)
        # Preparing keeps builds from starting while the sources are rewritten.
        release.status = Release.Status.PREPARING
        release.status_message = ''
        release.save(update_fields=['status', 'status_message', 'updated_at'])
        release_tasks.update_release_spec_task.delay(release.id, bool(request.data.get('fresh', False)), *previous)
        return Response({'detail': 'Spec update queued', 'status': release.status},
                        status=status.HTTP_202_ACCEPTED)

    @action(detail=True, methods=['post'])
    def new_version(self, request, pk=None):
        """POST /api/releases/{id}/new_version/  body: {"version": "...", "git_ref": "..."}"""
        release = self.get_object()
        from backend.apps.builds.remote import validate_build_target
        try:
            build_target = validate_build_target(request.data.get('build_target', 'auto'))
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        if self._is_busy(release) or release.tests.filter(active=True).exists():
            return Response({'detail': 'A build of this release is already in progress.'},
                            status=status.HTTP_409_CONFLICT)
        serializer = NewVersionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        version = serializer.validated_data['version']
        release.version = version
        release.git_ref = serializer.validated_data['git_ref']
        release.status = Release.Status.PREPARING
        release.status_message = ''
        release.save(update_fields=['version', 'git_ref', 'status', 'status_message', 'updated_at'])
        release_tasks.ensure_release_package(release)
        options = {'changelog_note': f"Update to {version}"}
        if build_target != 'auto':
            options['build_target'] = build_target
        release_tasks.start_release_build_task.delay(release.id, **options)
        return Response(ReleaseSerializer(release, context={'request': request}).data,
                        status=status.HTTP_202_ACCEPTED)

    @action(detail=False, methods=['post'])
    def templates(self, request):
        """
        POST /api/releases/templates/  body: {"spec_repo_url", "spec_repo_ref", "spec_repo_credential", "release"}

        Templates defined in the reqpm.yaml of a release resources repository.
        """
        serializer = ResourceTemplatesSerializer(
            data=request.data, context={'request': request, 'releases': self.get_queryset()},
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        release = Release(
            spec_repo_url=data['spec_repo_url'], spec_repo_ref=data['spec_repo_ref'],
            spec_repo_credential=data['spec_repo_credential'],
        )
        try:
            templates = release_tasks.list_resource_templates(release)
        except (release_tasks.ReleaseError, TemplateError, OSError, ValueError) as exc:
            raise ValidationError({'detail': str(exc)}) from exc
        return Response({'templates': [
            {key: value for key, value in template.items() if key not in ('prepare', 'test')}
            | {'has_test': bool(template['test'])}
            for template in templates
        ]})

    @action(detail=True, methods=['get'])
    def builds(self, request, pk=None):
        release = self.get_object()
        return Response(ReleaseBuildSerializer(release.builds.all(), many=True).data)

    @action(detail=True, methods=['get', 'post'])
    def test(self, request, pk=None):
        release = self.get_object()
        if request.method == 'GET':
            current = release.tests.first()
            return Response(ReleaseTestSerializer(current, context={'request': request}).data
                            if current else None)
        try:
            with transaction.atomic():
                release = Release.objects.select_for_update().get(pk=release.pk)
                if self._is_busy(release):
                    return Response({'detail': 'Wait for the build to finish.'}, status=409)
                build = release.builds.filter(status='completed').first()
                if not build:
                    return Response({'detail': 'A completed build is required for testing.'}, status=400)
                if not test_config(build):
                    return Response({'detail': f'The template of the latest completed build defines no test '
                                               f'for EL{build.rhel_version}.'}, status=400)
                if not build.repo_path or not build.rpm_files:
                    return Response({'detail': 'The completed build has no repository or RPMs.'}, status=400)
                current = ReleaseTest.objects.create(release=release, build=build)
                transaction.on_commit(lambda: self._queue_test(current, 'releases.start_test'))
        except IntegrityError:
            return Response({'detail': 'Another test VM is active. Stop it before starting a test.'}, status=409)
        return Response(ReleaseTestSerializer(current, context={'request': request}).data, status=202)

    @action(detail=True, methods=['post'])
    def stop_test(self, request, pk=None):
        release = self.get_object()
        with transaction.atomic():
            current = release.tests.select_for_update().filter(active=True).first()
            if not current:
                return Response({'detail': 'No active test exists.'}, status=409)
            current.status = ReleaseTest.Status.STOPPING
            current.status_message = 'Stop requested; removing test resources.'
            current.save(update_fields=['status', 'status_message', 'updated_at'])
            transaction.on_commit(lambda: self._queue_test(current, 'releases.stop_test'))
        return Response(ReleaseTestSerializer(current, context={'request': request}).data, status=202)

    @action(detail=True, methods=['get', 'post'])
    def spec_packages(self, request, pk=None):
        from django.db import transaction
        from backend.apps.packages.models import SpecFileRevision
        from backend.apps.releases.spec_structure import edit_spec_fields, spec_packages

        release = self.get_object()
        if not release.package_id:
            return Response({'detail': 'No release package exists.'}, status=status.HTTP_404_NOT_FOUND)
        if request.method == 'GET':
            latest = release.package.spec_revisions.order_by('-created_at', '-id').first()
            if not latest:
                return Response({'detail': 'No spec exists yet; prepare or build the release first.'},
                                status=status.HTTP_404_NOT_FOUND)
            return Response({'revision_id': latest.id, 'packages': spec_packages(latest.content)})
        with transaction.atomic():
            locked = Release.objects.select_for_update().get(pk=release.pk)
            if self._is_busy(locked) or locked.status == Release.Status.BUILDING:
                return Response({'detail': 'Wait for the current build to finish.'},
                                status=status.HTTP_409_CONFLICT)
            latest = locked.package.spec_revisions.order_by('-created_at', '-id').first()
            if not latest or request.data.get('revision_id') != latest.id:
                return Response({'detail': 'The spec changed. Reload before editing.'},
                                status=status.HTTP_409_CONFLICT)
            try:
                content = edit_spec_fields(latest.content, request.data.get('changes'))
            except ValueError as exc:
                return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
            if content == latest.content:
                return Response({'detail': 'No changes were made.'}, status=status.HTTP_400_BAD_REQUEST)
            revision = SpecFileRevision.objects.create(
                package=locked.package, content=content, created_by=request.user,
                commit_message='Edit RPM package fields',
            )
        return Response({'revision_id': revision.id, 'packages': spec_packages(content)})

    def _repo_base_url(self, request, release, rhel_version) -> str:
        return request.build_absolute_uri(f'/api/releases/{release.id}/repo/latest/el{rhel_version}/')

    @action(detail=True, methods=['get'])
    def repo_file(self, request, pk=None):
        """GET /api/releases/{id}/repo_file/ — dnf .repo file for the latest completed build."""
        release = self.get_object()
        build = release.builds.filter(status='completed').order_by('-created_at').first()
        if build is None:
            return Response({'detail': 'No completed build yet.'}, status=status.HTTP_404_NOT_FOUND)
        content = (
            f"[reqpm-release-{release.name}]\n"
            f"name={release.name} {build.version} (ReqPM release)\n"
            f"baseurl={self._repo_base_url(request, release, build.rhel_version)}\n"
            "enabled=1\n"
            "gpgcheck=0\n"
            "# Prefer the release's dependency versions over newer distro packages.\n"
            "priority=1\n"
        )
        response = HttpResponse(content, content_type='text/plain')
        response['Content-Disposition'] = f'attachment; filename="reqpm-release-{release.name}.repo"'
        return response


class ReleaseRepoFileView(APIView):
    """
    Serve repository files for dnf: /api/releases/{id}/repo/<version|latest>/el<N>/...

    Public when the release has ``public_repo`` set, otherwise only for users with
    access to the release's project. Directories are shown as an index.
    """

    permission_classes = [AllowAny]

    def get(self, request, pk, subpath):
        release = Release.objects.select_related('project').filter(pk=pk).first()
        if release is None:
            raise Http404
        if not release.public_repo:
            user = request.user
            if not user.is_authenticated:
                return Response({'detail': 'Authentication required.'}, status=status.HTTP_401_UNAUTHORIZED)
            project = release.project
            if not (user.is_staff or project.owner_id == user.id
                    or project.collaborators.filter(user=user).exists()):
                raise Http404
        from backend.apps.packages.artifact_paths import release_repository_root
        root = release_repository_root(release.id).resolve()
        target = (root / subpath).resolve()
        if root not in target.parents:
            raise Http404
        if target.is_dir():
            if not request.path.endswith('/'):
                return HttpResponseRedirect(request.path + '/')
            entries = sorted(target.iterdir(), key=lambda entry: (entry.is_file(), entry.name))
            names = [entry.name + ('/' if entry.is_dir() else '') for entry in entries
                     if not entry.name.startswith('.')]
            return HttpResponse(format_html(
                '<!doctype html><title>{0}</title><h1>{0}</h1><ul><li><a href="../">../</a></li>{1}</ul>',
                f'{release.name}: {subpath}', format_html_join('', '<li><a href="{0}">{0}</a></li>', zip(names)),
            ))
        if not target.is_file():
            raise Http404
        content_type = mimetypes.guess_type(target.name)[0] or 'application/octet-stream'
        if target.suffix == '.rpm':
            content_type = 'application/x-rpm'
        return FileResponse(target.open('rb'), content_type=content_type)
