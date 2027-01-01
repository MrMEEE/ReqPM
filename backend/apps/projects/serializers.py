"""
Serializers for Projects app
"""
from rest_framework import serializers
from backend.apps.core.credentials import check_attachment
from backend.apps.projects.models import (
    Project, ProjectBranch, ProjectBuildConfig, ProjectCollaborator
)
from backend.apps.users.serializers import UserSerializer
from backend.core.git_auth import is_remote_git_url


class ProjectBranchSerializer(serializers.ModelSerializer):
    """Serializer for ProjectBranch model"""
    
    class Meta:
        model = ProjectBranch
        fields = [
            'id', 'name', 'commit_hash', 'is_tag',
            'last_updated'
        ]
        read_only_fields = ['id', 'last_updated']


class ProjectBuildConfigSerializer(serializers.ModelSerializer):
    """Serializer for ProjectBuildConfig model"""
    
    created_by = UserSerializer(read_only=True)
    
    class Meta:
        model = ProjectBuildConfig
        fields = [
            'id', 'name', 'description', 'rhel_version',
            'build_options', 'is_default',
            'created_by', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'created_by', 'created_at', 'updated_at']


class ProjectCollaboratorSerializer(serializers.ModelSerializer):
    """Serializer for ProjectCollaborator model"""
    
    user = UserSerializer(read_only=True)
    user_id = serializers.IntegerField(write_only=True)
    added_by = UserSerializer(read_only=True)
    
    class Meta:
        model = ProjectCollaborator
        fields = [
            'id', 'user', 'user_id', 'role', 'permissions',
            'added_by', 'added_at'
        ]
        read_only_fields = ['id', 'user', 'added_by', 'added_at']


class ProjectListSerializer(serializers.ModelSerializer):
    """Lightweight serializer for project listings"""
    
    owner = UserSerializer(read_only=True)
    package_count = serializers.SerializerMethodField()
    branch = serializers.CharField(source='git_branch')
    tag = serializers.CharField(source='git_tag', allow_blank=True, required=False)
    
    class Meta:
        model = Project
        fields = [
            'id', 'name', 'description', 'git_url', 'branch', 'tag',
            'status', 'owner', 'build_version', 'python_version',
            'rhel_version', 'package_count', 'created_at', 'updated_at', 'last_build_at'
        ]
        read_only_fields = [
            'id', 'status', 'owner', 'package_count',
            'created_at', 'updated_at', 'last_build_at'
        ]
    
    def get_package_count(self, obj):
        """Get count of packages for this project"""
        return obj.packages.exclude_releases().count()


class ProjectDetailSerializer(serializers.ModelSerializer):
    """Detailed serializer for project with all related data"""
    
    owner = UserSerializer(read_only=True)
    branches = ProjectBranchSerializer(many=True, read_only=True)
    build_configs = ProjectBuildConfigSerializer(many=True, read_only=True)
    collaborators = ProjectCollaboratorSerializer(many=True, read_only=True)
    package_count = serializers.SerializerMethodField()
    build_count = serializers.SerializerMethodField()
    branch = serializers.CharField(source='git_branch')
    tag = serializers.CharField(source='git_tag', allow_blank=True, required=False)
    
    class Meta:
        model = Project
        fields = [
            'id', 'name', 'description', 'git_url', 'branch', 'tag',
            'git_commit', 'requirements_files', 'build_version', 'python_version',
            'rhel_version',
            'status', 'status_message', 'source_update_graph_pending', 'owner',
            'git_ssh_key', 'git_api_token', 'git_credential',
            'spec_repo_url', 'spec_repo_ssh_key', 'spec_repo_api_token',
            'parallel_builds', 'build_repositories', 'enable_epel',
            'branches', 'build_configs', 'collaborators',
            'package_count', 'build_count',
            'created_at', 'updated_at', 'last_build_at', 'last_pulled_at'
        ]
        read_only_fields = [
            'id', 'git_commit', 'status', 'status_message', 'source_update_graph_pending', 'owner',
            'branches', 'build_configs', 'collaborators',
            'package_count', 'build_count',
            'created_at', 'updated_at', 'last_build_at', 'last_pulled_at'
        ]
        extra_kwargs = {
            'git_ssh_key': {'write_only': True},
            'git_api_token': {'write_only': True},
            'spec_repo_ssh_key': {'write_only': True},
            'spec_repo_api_token': {'write_only': True}
        }
    
    def get_package_count(self, obj):
        """Get count of packages for this project"""
        return obj.packages.exclude_releases().count()
    
    def get_build_count(self, obj):
        """Get count of builds for this project"""
        return obj.build_jobs.count()


class ProjectCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating new projects"""
    
    branch = serializers.CharField(source='git_branch', default='main')
    tag = serializers.CharField(source='git_tag', allow_blank=True, required=False, default='')
    rhel_versions = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_empty=True,
    )

    @staticmethod
    def _normalize_rhel_versions(raw_versions):
        """Normalize version values to sorted string list like ['8','9','10']."""
        out = []
        seen = set()
        for item in (raw_versions or []):
            s = str(item).strip()
            if not s:
                continue
            if s.isdigit():
                s = str(int(s))
            if s not in {'8', '9', '10'}:
                continue
            if s not in seen:
                seen.add(s)
                out.append(s)
        return sorted(out, key=int)
    
    class Meta:
        model = Project
        fields = [
            'name', 'description', 'git_url', 'branch', 'tag',
            'requirements_files', 'build_version', 'rhel_version', 'rhel_versions', 'python_version',
            'git_ssh_key', 'git_api_token', 'git_credential'
        ]
        extra_kwargs = {
            'git_ssh_key': {'write_only': True, 'required': False},
            'git_api_token': {'write_only': True, 'required': False},
            'requirements_files': {'required': False, 'default': list},
            'build_version': {'required': False},
            'rhel_version': {'required': False},
            'python_version': {'required': False, 'default': 'default'}
        }
    
    def validate_git_url(self, value):
        if not is_remote_git_url(value):
            raise serializers.ValidationError(
                'Enter an https:// or SSH (git@host:org/repo.git) repository URL.')
        return value

    def validate(self, attrs):
        problem = check_attachment(
            self.context['request'].user, attrs.get('git_credential'), attrs.get('git_url', ''))
        if problem:
            raise serializers.ValidationError({'git_credential': problem})
        return attrs

    def create(self, validated_data):
        """Create project and trigger initial sync"""
        raw_rhel_versions = validated_data.pop('rhel_versions', None)

        normalized_versions = self._normalize_rhel_versions(raw_rhel_versions)
        user_provided_rhel = 'rhel_version' in getattr(self, 'initial_data', {}) and str(self.initial_data.get('rhel_version') or '').strip() != ''
        chosen_rhel = str(validated_data.get('rhel_version') or '').strip() if user_provided_rhel else ''
        if not chosen_rhel:
            # If user selected from rhel_versions UI, use the highest selected
            # version as the project's primary rhel_version.
            chosen_rhel = normalized_versions[-1] if normalized_versions else '9'
        elif chosen_rhel.isdigit():
            chosen_rhel = str(int(chosen_rhel))

        if chosen_rhel not in {'8', '9', '10'}:
            chosen_rhel = '9'

        if chosen_rhel not in normalized_versions:
            normalized_versions.append(chosen_rhel)
            normalized_versions = sorted(set(normalized_versions), key=int)

        validated_data['rhel_version'] = chosen_rhel
        validated_data['rhel_versions'] = normalized_versions

        # Set owner to current user
        validated_data['owner'] = self.context['request'].user
        validated_data['status'] = 'pending'
        
        # Set defaults for required fields if not provided
        if 'build_version' not in validated_data:
            validated_data['build_version'] = '1.0'
        
        project = Project.objects.create(**validated_data)
        
        # Trigger clone task
        from backend.apps.projects.tasks import clone_project_task
        clone_project_task.delay(project.id)
        
        return project


class ProjectUpdateSerializer(serializers.ModelSerializer):
    """Serializer for updating projects"""
    
    branch = serializers.CharField(source='git_branch', required=False)
    tag = serializers.CharField(source='git_tag', allow_blank=True, required=False)
    rhel_versions = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        allow_empty=True,
    )

    @staticmethod
    def _normalize_rhel_versions(raw_versions):
        out = []
        seen = set()
        for item in (raw_versions or []):
            s = str(item).strip()
            if not s:
                continue
            if s.isdigit():
                s = str(int(s))
            if s not in {'8', '9', '10'}:
                continue
            if s not in seen:
                seen.add(s)
                out.append(s)
        return sorted(out, key=int)
    
    class Meta:
        model = Project
        fields = [
            'name', 'description', 'branch', 'tag',
            'requirements_files', 'build_version', 'python_version', 'rhel_version', 'rhel_versions',
            'parallel_builds', 'build_repositories', 'enable_epel',
            'git_ssh_key', 'git_api_token', 'git_credential',
            'spec_repo_url', 'spec_repo_ssh_key', 'spec_repo_api_token'
        ]
        extra_kwargs = {
            'git_ssh_key': {'write_only': True, 'required': False},
            'git_api_token': {'write_only': True, 'required': False},
            'spec_repo_ssh_key': {'write_only': True, 'required': False},
            'spec_repo_api_token': {'write_only': True, 'required': False}
        }

    def validate_git_credential(self, credential):
        problem = check_attachment(
            self.context['request'].user, credential, self.instance.git_url,
            self.instance.git_credential, self.instance.git_url,
        )
        if problem:
            raise serializers.ValidationError(problem)
        return credential

    def validate_build_repositories(self, value):
        from backend.plugins.builders.repositories import parse_external_repositories
        try:
            parse_external_repositories(value)
        except ValueError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        return value
    
    def update(self, instance, validated_data):
        """Update project and trigger sync if git ref changed"""
        raw_rhel_versions = validated_data.pop('rhel_versions', None)
        if raw_rhel_versions is not None:
            normalized_versions = self._normalize_rhel_versions(raw_rhel_versions)
            chosen_rhel = str(validated_data.get('rhel_version') or instance.rhel_version or '').strip()
            if chosen_rhel.isdigit():
                chosen_rhel = str(int(chosen_rhel))
            if chosen_rhel not in {'8', '9', '10'}:
                chosen_rhel = normalized_versions[-1] if normalized_versions else '9'
            if chosen_rhel not in normalized_versions:
                normalized_versions.append(chosen_rhel)
                normalized_versions = sorted(set(normalized_versions), key=int)
            validated_data['rhel_version'] = chosen_rhel
            validated_data['rhel_versions'] = normalized_versions

        branch_changed = 'git_branch' in validated_data and validated_data['git_branch'] != instance.git_branch
        tag_changed = 'git_tag' in validated_data and validated_data['git_tag'] != instance.git_tag
        requirements_changed = 'requirements_files' in validated_data and validated_data['requirements_files'] != instance.requirements_files
        python_version_changed = 'python_version' in validated_data and validated_data['python_version'] != instance.python_version
        credential_changed = ('git_credential' in validated_data
                              and validated_data['git_credential'] != instance.git_credential)
        
        project = super().update(instance, validated_data)
        
        # Trigger sync if the git ref or the credential changed
        if branch_changed or tag_changed or credential_changed:
            from backend.apps.projects.tasks import clone_project_task
            clone_project_task.delay(project.id)
        # Trigger re-analysis if requirements files changed
        elif requirements_changed:
            from backend.apps.projects.tasks import analyze_requirements_task
            analyze_requirements_task.delay(project.id)
        # Trigger spec regeneration if python_version changed
        elif python_version_changed:
            from backend.apps.packages.tasks import generate_all_spec_files_task
            generate_all_spec_files_task.delay(project.id)
        
        return project
