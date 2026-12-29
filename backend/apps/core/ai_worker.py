"""Track queued and running AI work for the optional Kubernetes worker."""

import time
from uuid import uuid4

import redis
from celery import Task
from django.conf import settings


WORK_KEY = 'reqpm:ai-worker:work'
WORK_TTL = 7200


def managed_ai_worker():
    return settings.REQPM.get('AI_KUBERNETES_MANAGED', False)


def _client():
    return redis.from_url(settings.CELERY_BROKER_URL)


def register_ai_work(task_id):
    client = _client()
    with client.pipeline(transaction=True) as pipe:
        pipe.zadd(WORK_KEY, {task_id: time.time() + WORK_TTL})
        pipe.expire(WORK_KEY, WORK_TTL + 60)
        pipe.execute()


def finish_ai_work(task_id):
    _client().zrem(WORK_KEY, task_id)


def has_ai_work():
    client = _client()
    with client.pipeline(transaction=True) as pipe:
        pipe.zremrangebyscore(WORK_KEY, '-inf', time.time())
        pipe.zcard(WORK_KEY)
        return bool(pipe.execute()[1])


class AIWorkTask(Task):
    """Reserve AI capacity before publishing rather than in a Celery signal."""

    abstract = True

    def apply_async(
        self, args=None, kwargs=None, task_id=None, producer=None,
        link=None, link_error=None, shadow=None, **options,
    ):
        if managed_ai_worker():
            task_id = task_id or str(uuid4())
            register_ai_work(task_id)
        return super().apply_async(
            args=args, kwargs=kwargs, task_id=task_id, producer=producer,
            link=link, link_error=link_error, shadow=shadow, **options,
        )
