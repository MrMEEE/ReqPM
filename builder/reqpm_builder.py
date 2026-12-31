#!/usr/bin/env python3
"""
ReqPM remote builder: run a server's RPM builds on this machine with podman.

The builder polls the server over HTTPS, runs every build in the same container
image the server's build pods use, and uploads the logs and RPMs. It needs only
Python 3 and podman; see docs/REMOTE_BUILDERS.md. Normally started with
``./reqpm.sh start-builders``.
"""
import argparse
import fcntl
import hashlib
import json
import logging
import math
import os
import platform
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

PROTOCOL = 1
POLL_SECONDS = 3
CHUNK = 1024 * 1024
# Take no new builds for a while after this machine failed to run one.
BACKOFF_SECONDS = 60
LOG_NAMES = ('root.log', 'build.log', 'state.log', 'hw_info.log')
CONTROL_DIR = '/var/run/reqpm-builder'
MOCK_CACHE_VOLUME = 'reqpm-builder-mock-cache'

logger = logging.getLogger('reqpm-builder')


class Cancelled(Exception):
    """The server no longer wants this build."""


class Server:
    def __init__(self, url, token, ca_file=None, insecure=False):
        url = url.rstrip('/')
        if '://' not in url:
            url = f'https://{url}'
        url = url.removesuffix('/api')
        self.base = f'{url}/api/builder-agent/'
        self.token = token
        self.context = ssl.create_default_context(cafile=ca_file)
        if insecure:
            self.context.check_hostname = False
            self.context.verify_mode = ssl.CERT_NONE

    def open(self, method, path, data=None, headers=None):
        request = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={'Authorization': f'Builder {self.token}', **(headers or {})},
        )
        try:
            return urllib.request.urlopen(request, timeout=140, context=self.context)
        except urllib.error.HTTPError as exc:
            if exc.code == 410:
                raise Cancelled from exc
            raise

    def json(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        with self.open(method, path, data, {'Content-Type': 'application/json'}) as response:
            content = response.read()
        return json.loads(content) if content else {}

    def download(self, path, destination):
        partial = destination.with_name(f'{destination.name}.part')
        with self.open('GET', path) as response, open(partial, 'wb') as handle:
            shutil.copyfileobj(response, handle, CHUNK)
        partial.replace(destination)

    def upload(self, path, source):
        with open(source, 'rb') as handle:
            self.open('PUT', path, handle, {
                'Content-Type': 'application/octet-stream',
                'Content-Length': str(os.fstat(handle.fileno()).st_size),
            }).close()


def podman(*args, check=True, **kwargs):
    result = subprocess.run(['podman', *args], capture_output=True, text=True, **kwargs)
    if check and result.returncode:
        raise RuntimeError(f'podman {args[0]} failed: {result.stderr.strip()}')
    return result


def remove_tree(path):
    """Delete build files, including ones owned by rootless podman's sub-users."""
    if not path.exists():
        return
    try:
        shutil.rmtree(path)
    except OSError:
        podman('unshare', 'rm', '-rf', str(path), check=False)


def memory_option(value):
    """Turn a Kubernetes (8Gi) or Mock (8G) size into podman's form, or ''."""
    text = str(value or '').strip().lower().removesuffix('b').removesuffix('i')
    return text if text[:-1].isdigit() and text[-1:] in ('k', 'm', 'g') else ''


class Images:
    """Pull the server's build image, keeping only the version in use."""

    def __init__(self, server, data_dir, ca_file, insecure):
        self.server = server
        self.state = data_dir / 'images.json'
        self.lock = threading.Lock()
        self.tls = []
        if insecure:
            self.tls = ['--tls-verify=false']
        elif ca_file:
            certs = data_dir / 'certs'
            certs.mkdir(exist_ok=True)
            shutil.copy(ca_file, certs / 'reqpm.crt')
            self.tls = ['--cert-dir', str(certs)]

    def ensure(self, image, build_id, job_dir):
        with self.lock:
            if podman('image', 'exists', image, check=False).returncode == 0:
                return
            login = self.server.json('GET', f'builds/{build_id}/registry-token/')
            authfile = str(job_dir / 'auth.json')
            registry = image.split('/', 1)[0]
            podman('login', *self.tls, '--authfile', authfile, '-u', login['username'],
                   '--password-stdin', registry, input=login['token'])
            logger.info('Pulling %s', image)
            podman('pull', '--quiet', *self.tls, '--authfile', authfile, image)
            self._prune(image)

    def _prune(self, current):
        try:
            previous = json.loads(self.state.read_text())
        except (OSError, ValueError):
            previous = []
        # Removal fails harmlessly for an image a running build still uses.
        kept = [image for image in previous
                if image != current and podman('rmi', image, check=False).returncode]
        self.state.write_text(json.dumps([*kept, current]))


class RepoCache:
    """Mirror project repositories, downloading only files that changed."""

    def __init__(self, server, root):
        self.server = server
        self.root = root
        self.locks = {}
        self.guard = threading.Lock()

    def snapshot(self, build_id, repo_path, destination):
        """Hard-link the current repository into destination; False if it is empty."""
        key = hashlib.sha256(repo_path.encode()).hexdigest()[:16]
        with self.guard:
            lock = self.locks.setdefault(key, threading.Lock())
        with lock:
            cache = self.root / key
            for attempt in range(3):
                try:
                    wanted = self._sync(build_id, cache)
                    break
                except urllib.error.HTTPError as exc:
                    # The server replaced the repository metadata during the sync.
                    if exc.code != 404 or attempt == 2:
                        raise
            for relative in wanted:
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                os.link(cache / relative, target)
            return bool(wanted)

    def _sync(self, build_id, cache):
        entries = self.server.json('GET', f'builds/{build_id}/files/')['repo']
        cache.mkdir(parents=True, exist_ok=True)
        wanted = set()
        for entry in entries:
            relative = Path(entry['path'])
            if relative.is_absolute() or '..' in relative.parts:
                raise ValueError(f'Unsafe repository path: {relative}')
            wanted.add(relative)
            target = cache / relative
            stamp = (entry['size'], entry['mtime'])
            if target.is_file() and (target.stat().st_size, target.stat().st_mtime_ns) == stamp:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            query = urllib.parse.urlencode({'path': entry['path']})
            self.server.download(f'builds/{build_id}/repo/?{query}', target)
            os.utime(target, ns=(entry['mtime'], entry['mtime']))
        for path in cache.rglob('*'):
            if path.is_file() and path.relative_to(cache) not in wanted:
                path.unlink()
        return wanted


class Build(threading.Thread):
    def __init__(self, agent, job):
        super().__init__(name=f'build-{job["id"]}')
        self.agent = agent
        self.job = job
        self.id = job['id']
        self.container = f'reqpm-build-{self.id}'
        self.directory = agent.data_dir / 'jobs' / str(self.id)
        self.cancelled = threading.Event()
        self.offsets = {}

    def run(self):
        server = self.agent.server
        label = f'Build {self.id} (package {self.job["package_id"]})'
        logger.info('%s started', label)
        try:
            result = self._build()
            server.json('POST', f'builds/{self.id}/result/', {'result': result})
            logger.info('%s %s', label, 'succeeded' if result['success'] else 'failed')
        except Cancelled:
            logger.info('%s stopped', label)
        except Exception as exc:
            if not self.agent.stopping.is_set():
                logger.exception('%s could not run here', label)
                self.agent.back_off()
            try:
                server.json('POST', f'builds/{self.id}/result/', {'abandoned': True})
            except Exception as report:
                logger.warning('%s: could not return it to the server: %s', label, report)
        finally:
            podman('rm', '--force', '--ignore', self.container, check=False)
            remove_tree(self.directory)

    def _check(self):
        if self.cancelled.is_set():
            raise Cancelled
        if self.agent.stopping.is_set():
            raise RuntimeError('The builder is stopping')

    def _build(self):
        remove_tree(self.directory)
        control, output, repo = (self.directory / name for name in ('control', 'output', 'repo'))
        for path in (control, output):
            path.mkdir(parents=True)
        image = self.job['image']
        self.agent.images.ensure(image, self.id, self.directory)
        self._check()

        request = dict(self.job['request'])
        srpm = self.directory / Path(request['srpm_path']).name
        self.agent.server.download(f'builds/{self.id}/srpm/', srpm)
        # Files are mounted where the server has them, so paths need no rewriting.
        mounts = [(control, CONTROL_DIR), (output, request['output_dir']),
                  (srpm, request['srpm_path'])]
        repo_path = request.get('local_repo_dir')
        if repo_path and self.agent.repos.snapshot(self.id, repo_path, repo):
            mounts.append((repo, repo_path))
        self._check()

        request['jobs'] = math.ceil(self.agent.cpus)
        request['result_path'] = f'{CONTROL_DIR}/result.json'
        (control / 'request.json').write_text(json.dumps(request))

        command = [
            'podman', 'run', '--name', self.container, '--replace', '--pull=never',
            '--label', 'reqpm-builder=1', '--privileged', '--user', '0',
            '--pids-limit=-1', '--cpus', str(self.agent.cpus),
            '--workdir', '/opt/app-root/src', '--env', 'PYTHONUNBUFFERED=1',
            '--volume', f'{MOCK_CACHE_VOLUME}:/var/cache/mock',
        ]
        memory = memory_option(self.agent.memory or self.job.get('memory_limit'))
        if memory:
            command += ['--memory', memory]
        for source, target in mounts:
            command += ['--volume', f'{source}:{target}']
        command += [
            '--entrypoint', '/usr/libexec/catatonit/catatonit', image, '--',
            'python', '-m', 'backend.plugins.builders.pod', f'{CONTROL_DIR}/request.json',
        ]

        started = time.monotonic()
        timed_out = False
        console = self.directory / 'console.log'
        with open(console, 'wb') as handle:
            process = subprocess.Popen(command, stdout=handle, stderr=subprocess.STDOUT)
            try:
                while process.poll() is None:
                    self._check()
                    if time.monotonic() - started > self.job['timeout']:
                        timed_out = True
                        break
                    self._upload_logs(output)
                    time.sleep(2)
            finally:
                if process.poll() is None:
                    podman('kill', self.container, check=False)
                    process.wait()

        self._check()
        self._upload_logs(output)
        result_file = control / 'result.json'
        if result_file.is_file() and not timed_out:
            result = json.loads(result_file.read_text())
            for rpm in sorted(output.glob('*.rpm')):
                self.agent.server.upload(
                    f'builds/{self.id}/output/{urllib.parse.quote(rpm.name)}/', rpm,
                )
            return result

        oom = podman('inspect', '--format', '{{.State.OOMKilled}}', self.container,
                     check=False).stdout.strip() == 'true'
        if not (timed_out or oom) and process.returncode in (125, 126, 127):
            raise RuntimeError(f'podman could not run the build: {_tail(console)}')
        resource = 'timeout' if timed_out else 'oom' if oom else ''
        reason = (f'Build timed out after {self.job["timeout"] // 60} minutes' if timed_out
                  else f'Build ran out of memory (limit {memory})' if oom
                  else 'Build container stopped without a result')
        return {
            'success': False, 'error_message': reason, 'resource_failure': resource,
            'log_output': f'{_tail(console)}\n{reason}',
            'build_duration': int(time.monotonic() - started),
        }

    def _upload_logs(self, output):
        for name in LOG_NAMES:
            try:
                with open(output / name, 'rb') as handle:
                    offset = self.offsets.get(name, 0)
                    if os.fstat(handle.fileno()).st_size < offset:
                        offset = 0
                    handle.seek(offset)
                    while chunk := handle.read(CHUNK):
                        self.agent.server.open(
                            'PUT', f'builds/{self.id}/logs/{name}/?offset={offset}', chunk,
                            {'Content-Type': 'application/octet-stream'},
                        ).close()
                        offset += len(chunk)
                        self.offsets[name] = offset
            except FileNotFoundError:
                continue
            except (OSError, urllib.error.URLError) as exc:
                # The same part is sent again next time.
                logger.warning('Build %s: could not send %s: %s', self.id, name, exc)


def _tail(path, size=100_000):
    with open(path, 'rb') as handle:
        handle.seek(max(os.fstat(handle.fileno()).st_size - size, 0))
        return handle.read().decode(errors='replace').strip()


class Agent:
    def __init__(self, args, server):
        self.server = server
        self.slots = args.builders
        self.cpus = args.cpus or max(1, (os.cpu_count() or 1) // args.builders)
        self.memory = args.memory
        self.data_dir = args.data_dir
        self.images = Images(server, self.data_dir, args.ca, args.insecure)
        self.repos = RepoCache(server, self.data_dir / 'repos')
        self.builds = {}
        self.draining = threading.Event()
        self.stopping = threading.Event()
        self.retry_after = 0

    def back_off(self):
        self.retry_after = time.monotonic() + BACKOFF_SECONDS

    def poll(self):
        available = not self.draining.is_set() and time.monotonic() >= self.retry_after
        return self.server.json('POST', 'poll/', {
            'protocol': PROTOCOL, 'hostname': socket.gethostname(),
            # Offer no capacity while unable to take builds.
            'slots': self.slots if available else 0,
            'running': list(self.builds),
            'accept': available and len(self.builds) < self.slots,
        })

    def run(self):
        connected = None
        while not self.stopping.is_set():
            self.builds = {pk: build for pk, build in self.builds.items() if build.is_alive()}
            if self.draining.is_set() and not self.builds:
                break
            try:
                reply = self.poll()
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 409):
                    logger.error('The server refused this builder: %s', _detail(exc))
                    self.stopping.set()
                    break
                if connected is not False:
                    logger.warning('Cannot reach the server, retrying: %s', exc)
                connected = False
            else:
                if connected is not True:
                    logger.info('Connected with %s build slot(s)', self.slots)
                connected = True
                for pk in reply.get('cancel', []):
                    if pk in self.builds:
                        self.builds[pk].cancelled.set()
                if job := reply.get('build'):
                    build = Build(self, job)
                    self.builds[build.id] = build
                    build.start()
            self.stopping.wait(POLL_SECONDS)
        for build in self.builds.values():
            build.join()
        try:
            # Withdraw this machine's capacity at once.
            self.server.json('POST', 'poll/', {'protocol': PROTOCOL, 'slots': 0,
                                               'hostname': socket.gethostname()})
        except Exception:
            pass
        logger.info('Stopped')


def _detail(error):
    try:
        return json.loads(error.read())['detail']
    except Exception:
        return str(error)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run ReqPM RPM builds on this machine.')
    parser.add_argument('-s', '--server', required=True, help='ReqPM address, e.g. https://reqpm.example')
    parser.add_argument('-b', '--builders', type=int, default=1, help='builds to run at once')
    parser.add_argument('--cpus', type=float, help='CPUs per build (default: all, split evenly)')
    parser.add_argument('--memory', help="memory per build, e.g. 8g (default: the server's limit)")
    tls = parser.add_mutually_exclusive_group()
    tls.add_argument('--ca', help='CA certificate of the server and its registry')
    tls.add_argument('--insecure', action='store_true', help='do not verify TLS certificates')
    parser.add_argument('--data-dir', type=Path,
                        default=Path.home() / '.local/share/reqpm-builder')
    parser.add_argument('--check', action='store_true', help='test the connection and token, then exit')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')

    token = os.environ.pop('REQPM_BUILDER_TOKEN', '').strip()
    if not token:
        parser.error('set REQPM_BUILDER_TOKEN to the token shown when the builder was added')
    if not 1 <= args.builders <= 64:
        parser.error('--builders must be between 1 and 64')
    if platform.machine() != 'x86_64':
        parser.error('only x86_64 machines can run builds')
    if not shutil.which('podman'):
        parser.error('podman is not installed (sudo dnf install podman)')

    server = Server(args.server, token, args.ca, args.insecure)
    if args.check:
        try:
            server.json('POST', 'poll/', {'protocol': PROTOCOL, 'slots': 0,
                                          'hostname': socket.gethostname()})
        except urllib.error.HTTPError as exc:
            print(f'The server refused this builder: {_detail(exc)}', file=sys.stderr)
            return 1
        except Exception as exc:
            print(f'Cannot reach {args.server}: {exc}', file=sys.stderr)
            return 1
        return 0

    args.data_dir = args.data_dir.expanduser().resolve()
    args.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = open(args.data_dir / 'lock', 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        parser.error(f'another builder is already using {args.data_dir}')
    # Leftovers of a builder that was killed.
    for job in (args.data_dir / 'jobs').glob('*'):
        podman('rm', '--force', '--ignore', f'reqpm-build-{job.name}', check=False)
        remove_tree(job)

    agent = Agent(args, server)
    signal.signal(signal.SIGTERM, lambda *_: agent.stopping.set())
    signal.signal(signal.SIGINT, lambda *_: agent.stopping.set())
    signal.signal(signal.SIGUSR1, lambda *_: agent.draining.set())
    agent.run()
    return 0


if __name__ == '__main__':
    sys.exit(main())
