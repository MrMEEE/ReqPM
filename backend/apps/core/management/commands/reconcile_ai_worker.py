import logging
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from kubernetes import client, config

from backend.apps.core.ai_worker import has_ai_work, managed_ai_worker
from backend.apps.core.models import SystemSettings

logger = logging.getLogger(__name__)


def reconcile(api, namespace):
    desired = int(SystemSettings.load().ai_fixer_enabled or has_ai_work())
    current = api.read_namespaced_deployment_scale('reqpm-ai', namespace)
    if current.spec.replicas != desired:
        api.patch_namespaced_deployment_scale(
            'reqpm-ai', namespace, {'spec': {'replicas': desired}},
        )
        logger.info('Set AI worker replicas to %s', desired)
    return desired


class Command(BaseCommand):
    help = 'Reconcile the Kubernetes AI worker with AI settings and queued work.'

    def handle(self, *args, **options):
        if not managed_ai_worker():
            raise CommandError('AI_KUBERNETES_MANAGED must be enabled.')
        config.load_incluster_config()
        api = client.AppsV1Api()
        namespace = settings.REQPM['RELEASE_TEST_NAMESPACE']
        while True:
            try:
                reconcile(api, namespace)
            except Exception:
                logger.exception('Could not reconcile the AI worker; keeping its current state')
            time.sleep(5)
