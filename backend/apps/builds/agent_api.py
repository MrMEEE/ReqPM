"""
HTTP API used by builder machines (``builder/reqpm_builder.py``).

A builder authenticates with its own token and only ever sees the builds it has
claimed. All traffic is initiated by the builder, so it needs no open ports.
"""
import asyncio
import ctypes
import hashlib
import json
import logging
import os
import re
from functools import wraps
from pathlib import Path

from django.conf import settings
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from backend.plugins.builders.base import BuildResult

from . import remote
from .models import RemoteBuild, RemoteBuilder

logger = logging.getLogger(__name__)

PROTOCOL = 1
MAX_SLOTS = 64
CHUNK = 1024 * 1024
_RPM_NAME = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9._+~^-]*\.rpm$')

try:
    _statx = ctypes.CDLL(None, use_errno=True).statx
    _statx.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_uint, ctypes.c_void_p]
except (OSError, AttributeError):
    _statx = None
_AT_FDCWD, _AT_STATX_FORCE_SYNC, _STATX_BASIC_STATS = -100, 0x2000, 0x7ff


def _look_again(directory):
    """
    Make this host's view of ``directory`` current.

    Other pods write the build files moments before a builder asks for them.
    Over NFS a host keeps answering "no such file" for up to a minute, above
    all for the directories the live log view polls, so ask the server instead.
    """
    if _statx is None:
        return
    directory = Path(directory)
    result = ctypes.create_string_buffer(256)
    # From the top down: a stale directory hides everything below it.
    for path in (*reversed(directory.parents), directory):
        _statx(_AT_FDCWD, os.fsencode(path), _AT_STATX_FORCE_SYNC, _STATX_BASIC_STATS, result)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _error(status, detail):
    return JsonResponse({'detail': detail}, status=status)


def _agent_view(method):
    def decorator(view):
        @wraps(view)
        def wrapper(request, *args, **kwargs):
            if request.method != method:
                return _error(405, f'Use {method}')
            scheme, _, token = request.headers.get('Authorization', '').partition(' ')
            builder = scheme == 'Builder' and token and RemoteBuilder.objects.filter(
                token_hash=token_hash(token.strip()),
            ).first()
            if not builder:
                return _error(401, 'Unknown builder token')
            return view(request, builder, *args, **kwargs)
        return csrf_exempt(wrapper)
    return decorator


def _build_view(method):
    """A view on a build this builder is currently running."""
    def decorator(view):
        @wraps(view)
        def wrapper(request, builder, build_id, *args, **kwargs):
            build = _running(builder, build_id)
            if build is None:
                return _error(410, 'This build is no longer wanted')
            return view(request, build, *args, **kwargs)
        return _agent_view(method)(wrapper)
    return decorator


def _running(builder, build_id):
    return remote.live_builds().filter(
        pk=build_id, builder=builder, status=RemoteBuild.Status.RUNNING,
    ).first()


def _json(request):
    try:
        data = json.loads(request.read() or b'{}')
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _claim(builder):
    from django.db.models import Q
    queued = remote.live_builds().filter(
        Q(requested_builder_id__isnull=True) | Q(requested_builder_id=builder.pk),
        status=RemoteBuild.Status.QUEUED,
    )
    for build in queued[:10]:
        # Only one builder wins the conditional update.
        if RemoteBuild.objects.filter(pk=build.pk, status=RemoteBuild.Status.QUEUED).update(
            status=RemoteBuild.Status.RUNNING, builder=builder, builder_seen_at=timezone.now(),
        ):
            return {
                'id': build.pk, 'package_id': build.package_id, 'image': build.image,
                'request': build.request, 'timeout': build.timeout,
                'memory_limit': build.memory_limit,
            }
    return None


@_agent_view('POST')
def poll(request, builder):
    """Heartbeat: report running builds, learn which to stop and claim a new one."""
    data = _json(request)
    if data is None:
        return _error(400, 'Expected a JSON object')
    if data.get('protocol') != PROTOCOL:
        return _error(409, f'This server needs builder protocol {PROTOCOL}; update the builder')
    try:
        slots = max(0, min(int(data.get('slots', 0)), MAX_SLOTS))
        running = [int(pk) for pk in data.get('running', [])]
    except (TypeError, ValueError):
        return _error(400, 'slots and running must be numbers')

    now = timezone.now()
    RemoteBuilder.objects.filter(pk=builder.pk).update(
        last_seen_at=now, slots=slots, hostname=str(data.get('hostname', ''))[:255],
    )
    wanted = remote.live_builds().filter(
        pk__in=running, builder=builder, status=RemoteBuild.Status.RUNNING,
    )
    wanted_ids = set(wanted.values_list('pk', flat=True))
    wanted.update(builder_seen_at=now)

    build = None
    if data.get('accept') and builder.enabled and len(running) < slots:
        build = _claim(builder)
    return JsonResponse({
        'cancel': [pk for pk in running if pk not in wanted_ids],
        'build': build,
        'enabled': builder.enabled,
    })


def _request_registry_token():
    from kubernetes import client

    from backend.plugins.builders.pod import _clients

    namespace, core = _clients()
    response = core.create_namespaced_service_account_token(
        settings.REQPM['BUILDER_PULL_SERVICE_ACCOUNT'], namespace,
        client.AuthenticationV1TokenRequest(
            spec=client.V1TokenRequestSpec(audiences=[], expiration_seconds=3600),
        ),
    )
    return response.status.token


@_build_view('GET')
def registry_token(request, build):
    """A short-lived, pull-only registry login."""
    try:
        token = _request_registry_token()
    except Exception:
        logger.exception('Could not create a registry token')
        return _error(503, 'Could not create a registry token; see the server log')
    return JsonResponse({'username': 'reqpm-builder', 'token': token})


def _repo_dir(build):
    path = build.request.get('local_repo_dir')
    if path:
        # createrepo_c replaces the metadata files.
        _look_again(Path(path) / 'repodata')
    return Path(path) if path and Path(path).is_dir() else None


@_build_view('GET')
def files(request, build):
    """List the project repository the build installs dependencies from."""
    repo = _repo_dir(build)
    entries = []
    if repo:
        for path in sorted(repo.rglob('*')):
            try:
                stat = path.stat()
            except FileNotFoundError:
                # createrepo_c replaces the metadata while builds are running.
                continue
            if path.is_file():
                entries.append({
                    'path': path.relative_to(repo).as_posix(),
                    'size': stat.st_size, 'mtime': stat.st_mtime_ns,
                })
    return JsonResponse({'repo': entries})


def _send_file(path):
    try:
        handle = open(path, 'rb')
    except OSError:
        return _error(404, 'No such file')

    # An async iterator, so the ASGI server does not load the whole file first.
    async def chunks():
        try:
            while chunk := await asyncio.to_thread(handle.read, CHUNK):
                yield chunk
        finally:
            handle.close()

    response = StreamingHttpResponse(chunks(), content_type='application/octet-stream')
    response['Content-Length'] = os.fstat(handle.fileno()).st_size
    return response


@_build_view('GET')
def srpm(request, build):
    _look_again(Path(build.request['srpm_path']).parent)
    return _send_file(build.request['srpm_path'])


@_build_view('GET')
def repo_file(request, build):
    repo = _repo_dir(build)
    if repo:
        path = (repo / request.GET.get('path', '')).resolve()
        if repo.resolve() in path.parents and path.is_file():
            return _send_file(path)
    return _error(404, 'No such file')


@_build_view('PUT')
def build_log(request, build, name):
    """Append to a Mock log at the given offset, where the live view reads it."""
    if name not in remote.LOG_NAMES:
        return _error(404, 'Unknown log')
    try:
        offset = max(int(request.GET.get('offset', 0)), 0)
    except ValueError:
        return _error(400, 'offset must be a number')
    path = Path(build.request['output_dir']) / name
    _look_again(path.parent)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT, 0o664), 'wb') as handle:
        handle.truncate(offset)
        handle.seek(offset)
        while chunk := request.read(CHUNK):
            handle.write(chunk)
    return HttpResponse(status=204)


@_build_view('PUT')
def output_file(request, build, name):
    if not _RPM_NAME.match(name):
        return _error(400, 'Only RPM files are accepted')
    output_dir = Path(build.request['output_dir'])
    _look_again(output_dir)
    partial = output_dir / f'.{name}.{build.pk}.part'
    try:
        with open(partial, 'wb') as handle:
            while chunk := request.read(CHUNK):
                handle.write(chunk)
        # The build may have been cancelled during the upload.
        if _running(build.builder, build.pk) is None:
            return _error(410, 'This build is no longer wanted')
        partial.replace(output_dir / name)
    finally:
        partial.unlink(missing_ok=True)
    return HttpResponse(status=204)


def _build_result(build, data):
    """Accept only known fields, with file paths inside the output directory."""
    output_dir = Path(build.request['output_dir'])
    _look_again(output_dir)
    result = BuildResult(
        success=data.get('success') is True,
        **{name: str(data.get(name) or '') for name in (
            'log_output', 'root_log_output', 'state_log_output', 'error_message',
            'resource_failure',
        )},
    )
    result.build_duration = int(data.get('build_duration') or 0)

    def uploaded(path):
        path = output_dir / Path(str(path)).name
        if not path.is_file():
            raise ValueError(f'{path.name} was not uploaded')
        return str(path)

    result.rpm_paths = [uploaded(path) for path in data.get('rpm_paths') or []]
    if data.get('srpm_path'):
        result.srpm_path = uploaded(data['srpm_path'])
    return result


@_build_view('POST')
def build_result(request, build):
    data = _json(request)
    if data is None:
        return _error(400, 'Expected a JSON object')
    if data.get('abandoned'):
        # The worker runs it in a build pod instead.
        status, result = RemoteBuild.Status.ABANDONED, None
    else:
        try:
            result = vars(_build_result(build, data.get('result') or {}))
        except (TypeError, ValueError, AttributeError) as exc:
            return _error(400, f'Invalid result: {exc}')
        status = RemoteBuild.Status.FINISHED
    RemoteBuild.objects.filter(pk=build.pk, status=RemoteBuild.Status.RUNNING).update(
        status=status, result=result,
    )
    return HttpResponse(status=204)
