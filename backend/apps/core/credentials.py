"""Credentials API and the checks for attaching a credential to a repository."""

import re

from rest_framework import mixins, serializers, viewsets
from rest_framework.permissions import IsAuthenticated

from backend.apps.core.models import Credential
from backend.core import git_auth


class CredentialSerializer(serializers.ModelSerializer):
    secret = serializers.CharField(write_only=True, required=False, allow_blank=True, trim_whitespace=False)
    used_by = serializers.SerializerMethodField()

    class Meta:
        model = Credential
        fields = ['id', 'name', 'type', 'secret', 'public_key', 'username', 'host', 'used_by', 'created_at']
        read_only_fields = ['public_key', 'created_at']

    def get_used_by(self, obj):
        projects = [f'Project {p.name}' for p in obj.projects.all()]
        releases = {r.name for r in [*obj.releases.all(), *obj.resource_releases.all()]}
        return projects + [f'Release {name}' for name in sorted(releases)]

    def validate_name(self, value):
        if Credential.objects.filter(owner=self.context['request'].user, name=value).exists():
            raise serializers.ValidationError('You already have a credential with this name.')
        return value

    def validate(self, attrs):
        secret = attrs.get('secret', '').strip()
        if attrs['type'] == Credential.Type.SSH:
            comment = f"reqpm-{re.sub(r'[^A-Za-z0-9._-]+', '-', attrs['name'])}"
            try:
                if secret:
                    private_key, public_key = git_auth.read_ssh_key(secret)
                else:
                    private_key, public_key = git_auth.generate_ssh_key(comment)
            except ValueError as exc:
                raise serializers.ValidationError({'secret': str(exc)}) from exc
            attrs.update(secret=git_auth.encrypt(private_key), public_key=public_key, host='', username='')
        else:
            if not secret or any(c.isspace() for c in secret):
                raise serializers.ValidationError({'secret': 'Paste the API token.'})
            host = attrs.get('host', '').strip().lower()
            if not re.fullmatch(r'[a-z0-9.-]+(:\d+)?', host):
                raise serializers.ValidationError({'host': 'Enter a host name such as github.com.'})
            attrs.update(secret=git_auth.encrypt(secret), host=host, public_key='')
        return attrs


class CredentialViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
                        mixins.DestroyModelMixin, viewsets.GenericViewSet):
    """The current user's Git credentials. Secrets can never be read back."""

    serializer_class = CredentialSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = None

    def get_queryset(self):
        return Credential.objects.filter(owner=self.request.user).prefetch_related(
            'projects', 'releases', 'resource_releases')

    def perform_create(self, serializer):
        serializer.save(owner=self.request.user)


def check_attachment(user, credential, url: str, previous_credential=None, previous_url: str = '') -> str:
    """
    Why ``user`` may not use ``credential`` for ``url``; empty when allowed.

    Someone else's credential may stay attached, but only its owner can choose it
    or point it at another repository.
    """
    if credential is None:
        return ''
    if credential == previous_credential and url == previous_url:
        return ''
    if credential.owner_id != user.id:
        return 'That credential belongs to another user. Choose one of your own or none.'
    return git_auth.url_problem(credential.type, credential.host, url)
