"""
Serializers for Repositories app
"""
from rest_framework import serializers
from backend.apps.repositories.models import (
    Repository, RepositoryPackage, RepositoryMetadata, RepositoryAccess
)


class RepositoryMetadataSerializer(serializers.ModelSerializer):
    """Serializer for RepositoryMetadata model"""
    
    class Meta:
        model = RepositoryMetadata
        fields = ['id', 'metadata_type', 'file_path', 'checksum', 'generated_at']
        read_only_fields = ['id', 'generated_at']


class RepositoryPackageSerializer(serializers.ModelSerializer):
    """Serializer for RepositoryPackage model"""
    
    class Meta:
        model = RepositoryPackage
        fields = [
            'id', 'name', 'version', 'release', 'arch', 'file_path',
            'file_size', 'checksum', 'checksum_type', 'added_at'
        ]
        read_only_fields = ['id', 'added_at']


class RepositoryAccessSerializer(serializers.ModelSerializer):
    """Serializer for RepositoryAccess model"""
    
    class Meta:
        model = RepositoryAccess
        fields = ['id', 'access_level', 'allowed_users', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']


class RepositoryListSerializer(serializers.ModelSerializer):
    """Lightweight serializer for repository listings"""
    
    project_name = serializers.CharField(source='project.name', read_only=True)

    class Meta:
        model = Repository
        fields = [
            'id', 'name', 'description', 'project', 'project_name',
            'rhel_version', 'architecture', 'repo_url', 'status',
            'package_count', 'created_at', 'last_updated'
        ]
        read_only_fields = [
            'id', 'project_name', 'status', 'package_count',
            'created_at', 'last_updated'
        ]


class RepositoryDetailSerializer(serializers.ModelSerializer):
    """Detailed serializer for repository with all data"""
    
    project_name = serializers.CharField(source='project.name', read_only=True)
    packages = RepositoryPackageSerializer(many=True, read_only=True)
    metadata = RepositoryMetadataSerializer(many=True, read_only=True)
    access = RepositoryAccessSerializer(source='access_control', read_only=True)
    repo_file_content = serializers.CharField(read_only=True)
    
    class Meta:
        model = Repository
        fields = [
            'id', 'name', 'description', 'project', 'project_name',
            'rhel_version', 'architecture', 'repo_path', 'baseurl', 'repo_url',
            'gpgkey_url', 'gpgcheck', 'status', 'status_message', 'package_count',
            'packages', 'metadata', 'access', 'repo_file_content',
            'created_at', 'last_updated'
        ]
        read_only_fields = [
            'id', 'project_name', 'status', 'status_message', 'package_count',
            'packages', 'metadata', 'access', 'repo_file_content',
            'created_at', 'last_updated'
        ]


class RepositoryCreateSerializer(serializers.ModelSerializer):
    """Serializer for creating repositories"""
    
    class Meta:
        model = Repository
        fields = [
            'name', 'description', 'project', 'rhel_version',
            'repo_path', 'baseurl', 'gpgkey_url', 'gpgcheck'
        ]
    
    def validate_repo_path(self, value):
        """Validate repo path"""
        import os
        from pathlib import Path
        
        path = Path(value)
        
        # Check if parent directory exists or can be created
        if not path.parent.exists():
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                raise serializers.ValidationError(
                    f"Cannot create repository directory: {e}"
                )
        
        return value
    
    def create(self, validated_data):
        """Create repository and initialize it"""
        validated_data['status'] = 'pending'
        repository = Repository.objects.create(**validated_data)
        
        # Trigger repository creation
        from backend.apps.repositories.tasks import create_repository_task
        create_repository_task.delay(repository.id)
        
        return repository


class RepositoryUpdateSerializer(serializers.ModelSerializer):
    """Serializer for updating repositories"""
    
    class Meta:
        model = Repository
        fields = [
            'name', 'description', 'baseurl', 'gpgkey_url', 'gpgcheck'
        ]
