"""
Serializers for releases
"""
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from rest_framework import serializers

from backend.apps.core.credentials import check_attachment
from backend.apps.packages.models import Package
from backend.apps.releases.models import ACTIVE_BUILD_STATUSES, Release, ReleaseBuild, ReleaseTest, RELEASE_NAME_RE, rpm_version_from_ref


class ReleaseTestSerializer(serializers.ModelSerializer):
    web_url = serializers.SerializerMethodField()
    login_username = serializers.SerializerMethodField()
    login_password = serializers.SerializerMethodField()

    class Meta:
        model = ReleaseTest
        fields = [
            'id', 'build', 'active', 'status', 'status_message', 'log', 'guest_ip',
            'web_url', 'login_username', 'login_password', 'created_at', 'updated_at',
        ]
        read_only_fields = fields

    def get_web_url(self, obj):
        if obj.status != ReleaseTest.Status.READY or not obj.web_port:
            return None
        if settings.REQPM.get('RELEASE_TEST_BACKEND') == 'kubernetes':
            domain = settings.REQPM['RELEASE_TEST_ROUTE_DOMAIN']
            return f'https://{obj.resource_name}.{domain}/' if domain else None
        host = settings.REQPM['RELEASE_TEST_WEB_HOST']
        if not host:
            request = self.context.get('request')
            if not request:
                return None
            host = urlsplit(f'http://{request.get_host()}').hostname
        if not host:
            return None
        if ':' in host:
            host = f'[{host}]'
        return f'https://{host}:{obj.web_port}/'

    def get_login_username(self, obj):
        return 'admin' if obj.web_port and obj.status == ReleaseTest.Status.READY else None

    def get_login_password(self, obj):
        if not self.get_login_username(obj):
            return None
        path = (Path(settings.REQPM['RELEASE_TEST_VM_DIR']).resolve() / str(obj.token)
                / 'private' / 'admin-password')
        return path.read_text()


class ReleaseBuildSerializer(serializers.ModelSerializer):
    rpm_names = serializers.SerializerMethodField()

    class Meta:
        model = ReleaseBuild
        fields = [
            'id', 'version', 'git_ref', 'git_commit', 'receptor_ref', 'receptor_commit', 'receptor_version',
            'spec_revision', 'rhel_version',
            'status', 'status_message', 'rpm_names', 'srpm_file', 'repo_path',
            'repo_package_count', 'unmet_requires', 'started_at', 'finished_at', 'created_at',
        ]
        read_only_fields = fields

    def get_rpm_names(self, obj):
        return [p.rsplit('/', 1)[-1] for p in obj.rpm_files or []]


class ReleaseSerializer(serializers.ModelSerializer):
    project_name = serializers.CharField(source='project.name', read_only=True)
    owner_username = serializers.CharField(source='owner.username', read_only=True, default=None)
    package_build_status = serializers.CharField(source='package.build_status', read_only=True, default=None)
    latest_build = serializers.SerializerMethodField()
    latest_test = serializers.SerializerMethodField()

    class Meta:
        model = Release
        fields = [
            'id', 'name', 'description', 'project', 'project_name', 'owner_username',
            'git_url', 'git_ref', 'version', 'spec_template', 'receptor_ref', 'spec_repo_url', 'spec_repo_ref', 'spec_path',
            'git_credential', 'spec_repo_credential',
            'enable_network', 'public_repo', 'package', 'package_build_status',
            'status', 'status_message', 'latest_build', 'latest_test', 'created_at', 'updated_at',
        ]
        read_only_fields = ['package', 'status', 'status_message', 'created_at', 'updated_at']
        extra_kwargs = {'version': {'required': False, 'allow_blank': True}}

    def get_latest_build(self, obj):
        build = obj.latest_build
        return ReleaseBuildSerializer(build).data if build else None

    def get_latest_test(self, obj):
        test = obj.tests.first()
        return ReleaseTestSerializer(test, context=self.context).data if test else None

    def validate_name(self, value):
        value = value.strip().lower()
        if not RELEASE_NAME_RE.match(value):
            raise serializers.ValidationError(
                'Use lowercase letters, digits and ". _ + -" (must start with a letter or digit).'
            )
        return value

    def validate_receptor_ref(self, value):
        value = value.strip()
        if self.instance and value != self.instance.receptor_ref:
            if (self.instance.status in (Release.Status.PREPARING, Release.Status.BUILDING)
                    or (self.instance.package and self.instance.package.build_status in ACTIVE_BUILD_STATUSES)):
                raise serializers.ValidationError('Wait for the current build to finish.')
        return value

    def validate_project(self, project):
        user = self.context['request'].user
        if not (user.is_staff or project.owner_id == user.id
                or project.collaborators.filter(user=user).exists()):
            raise serializers.ValidationError('You do not have access to this project.')
        return project

    def validate(self, attrs):
        instance = self.instance
        resource_fields = ('spec_repo_url', 'spec_repo_ref', 'spec_path')
        if instance and any(key in attrs and attrs[key] != getattr(instance, key)
                            for key in resource_fields):
            if (instance.status in (Release.Status.PREPARING, Release.Status.BUILDING)
                    or (instance.package and instance.package.build_status in ACTIVE_BUILD_STATUSES)):
                raise serializers.ValidationError(
                    {'spec_repo_url': 'Wait for the current build to finish before changing release resources.'}
                )
        for url_field, credential_field in (('git_url', 'git_credential'),
                                            ('spec_repo_url', 'spec_repo_credential')):
            previous_url = getattr(instance, url_field) if instance else ''
            previous = getattr(instance, credential_field) if instance else None
            url = attrs.get(url_field, previous_url)
            if url_field == 'spec_repo_url' and not url:
                attrs[credential_field] = None
                continue
            problem = check_attachment(
                self.context['request'].user, attrs.get(credential_field, previous), url,
                previous, previous_url,
            )
            if problem:
                raise serializers.ValidationError({credential_field: problem})
        if attrs.get('spec_path'):
            path = Path(attrs['spec_path'])
            if path.is_absolute() or '..' in path.parts:
                raise serializers.ValidationError({'spec_path': 'Use a path inside the release resources repository.'})
        version = attrs.get('version', instance.version if instance else '')
        git_ref = attrs.get('git_ref', instance.git_ref if instance else '')
        if not version:
            if not git_ref:
                raise serializers.ValidationError({'version': 'Provide a version or a git ref.'})
            version = rpm_version_from_ref(git_ref)
        attrs['version'] = rpm_version_from_ref(version)
        if not RELEASE_NAME_RE.match(attrs['version'].lower()):
            raise serializers.ValidationError({'version': 'Invalid RPM version (no "-" or spaces).'})

        name = attrs.get('name', instance.name if instance else '')
        project = attrs.get('project', instance.project if instance else None)
        clash = Package.objects.filter(project=project, name__iexact=name).exclude_releases()
        if project is not None and clash.exists():
            raise serializers.ValidationError(
                {'name': f'Project "{project.name}" already has a package named "{name}".'}
            )
        return attrs


class NewVersionSerializer(serializers.Serializer):
    version = serializers.CharField(required=False, allow_blank=True)
    git_ref = serializers.CharField(required=False, allow_blank=True)

    def validate(self, attrs):
        version = (attrs.get('version') or '').strip()
        git_ref = (attrs.get('git_ref') or '').strip()
        if not version and not git_ref:
            raise serializers.ValidationError('Provide a version or a git ref.')
        version = rpm_version_from_ref(version or git_ref)
        if not RELEASE_NAME_RE.match(version.lower()):
            raise serializers.ValidationError({'version': 'Invalid RPM version.'})
        return {'version': version, 'git_ref': git_ref}
