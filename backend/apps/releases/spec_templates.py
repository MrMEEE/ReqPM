"""
Built-in spec templates for releases plus the ReqPM-managed spec blocks.

Managed blocks are refreshed every time release sources are prepared, so the
rest of the spec (including manual and AI fixes) is preserved:

* ``# ReqPM:project-requires-begin`` / ``-end``: ``Requires`` on every built
  package of the dependency project.
* ``# ReqPM:project-buildrequires-begin`` / ``-end``: the same as
  ``BuildRequires``.
* ``%global with_ui 0|1``: follows the release's network setting (the AWX UI is
  fetched and built with npm, which needs network access inside mock).
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

TEMPLATE_PYTHON = 'python'
TEMPLATE_AWX = 'awx'

_BLOCK_RE = r'(^# ReqPM:{kind}-begin[^\n]*\n)(.*?)(^# ReqPM:{kind}-end[^\n]*$)'
_WITH_UI_RE = re.compile(r'^(%global\s+with_ui\s+)\S+', re.MULTILINE)


def _escape(text: str) -> str:
    return (text or '').replace('%', '%%')


def python_dist_name(name: str) -> str:
    """Normalized name as used in ``python3dist(...)`` provides."""
    return re.sub(r'[-_.]+', '-', name or '').lower()


def project_python_requires(release) -> list[str]:
    """``python3dist(...)`` names of the dependency project's successfully built packages."""
    from backend.apps.packages.models import Package

    rows = (Package.objects.filter(project_id=release.project_id, build_status='completed')
            .exclude(package_type=Package.PackageType.RELEASE)
            .values_list('python_name', 'name'))
    names = {python_dist_name(python_name or name) for python_name, name in rows}
    names.discard('')
    return sorted(names)


def _render_block(tag: str, names: list[str]) -> str:
    return ''.join(f"{tag + ':':<16}python3dist({n})\n" for n in names)


def apply_managed_blocks(spec: str, release) -> str:
    """Refresh the ReqPM-managed parts of ``spec`` for ``release``."""
    names = None
    for kind, tag in (('project-requires', 'Requires'), ('project-buildrequires', 'BuildRequires')):
        pattern = re.compile(_BLOCK_RE.format(kind=kind), re.MULTILINE | re.DOTALL)
        if not pattern.search(spec):
            continue
        if names is None:
            names = project_python_requires(release)
            if getattr(release, 'spec_template', None) == TEMPLATE_AWX:
                # AWX imports this while configuring logging, but its upstream
                # Python metadata does not declare it.
                names = sorted(set(names) | {'logutils'})
        body = _render_block(tag, names)
        spec = pattern.sub(lambda m: m.group(1) + body + m.group(3), spec)
    return _WITH_UI_RE.sub(lambda m: m.group(1) + ('1' if release.enable_network else '0'), spec, count=1)


def apply_receptor_spec(spec: str, version: str, go_version: str) -> str:
    """Add Receptor to a compatible AWX spec without regenerating existing content."""
    spec = re.sub(r'(?m)^%dir %attr\(0750,awx,awx\) %\{awx_home\}$',
                  '%dir %attr(0751,awx,awx) %{awx_home}', spec)
    marker = '# ReqPM:receptor-integration'
    if '%global reqpm_awx_version ' not in spec:
        spec, count = re.subn(
            r'(?m)^(Version:[^\n]*\n)',
            lambda match: match.group(1) + '%global reqpm_awx_version %{version}\n',
            spec, count=1,
        )
        if count != 1:
            raise ValueError('Cannot safely integrate Receptor: missing main Version header.')
    spec = spec.replace('%{version}', '%{reqpm_awx_version}')
    spec = spec.replace('%global reqpm_awx_version %{reqpm_awx_version}',
                        '%global reqpm_awx_version %{version}')
    if marker in spec:
        for required in ('%package -n receptor', '%files -n receptor', 'receptor-src.tar.gz'):
            if required not in spec:
                raise ValueError(f'Cannot safely update Receptor integration: missing {required}.')
        for name, value in (('receptor_version', version), ('receptor_go_version', go_version)):
            spec, count = re.subn(rf'(?m)^%global {name} \S+$', f'%global {name} {value}', spec)
            if count != 1:
                raise ValueError(f'Cannot safely update Receptor integration: missing {name} macro.')
        return spec
    if re.search(r'(?m)^%package\s+-n\s+receptor\s*$', spec):
        raise ValueError('The spec already defines receptor; integrate its source manually.')
    replacements = [
        (r'(?m)^BuildArch:\s*noarch\s*$', ''),
        (r'(?m)^%package -n awx-core\s*$', '%package -n awx-core\nBuildArch:      noarch'),
        (r'(?m)^%package -n awx-ui\s*$', '%package -n awx-ui\nBuildArch:      noarch'),
        (r'(?m)^%prep\s*$', '''%package -n receptor
Version:        %{receptor_version}
Summary:        Receptor mesh networking service
License:        Apache-2.0

%description -n receptor
Receptor mesh networking service for AWX.

%prep'''),
        (r'(?m)^%build\s*$', '''%build
pushd receptor-src
GOTOOLCHAIN=local GOPROXY=off CGO_ENABLED=0 go build -mod=vendor -buildvcs=false \\
    -ldflags "-X github.com/ansible/receptor/internal/version.Version=%{receptor_version}" \\
    -o receptor ./cmd/receptor-cl
popd'''),
        (r'(?m)^%install\s*$', '''%install
install -Dpm 0755 receptor-src/receptor %{buildroot}%{_bindir}/receptor'''),
        (r'(?m)^%changelog\s*$', '''%files -n receptor
%{_bindir}/receptor

%changelog'''),
    ]
    sources = [int(n) for n in re.findall(r'(?mi)^Source(\d+):', spec)]
    source_id = max(sources, default=0) + 1
    for pattern, replacement in replacements:
        spec, count = re.subn(pattern, lambda _: replacement, spec)
        if count != 1:
            raise ValueError(f'Cannot safely integrate Receptor: expected one {pattern} (found {count}).')
    header = (f'{marker}\n%global receptor_version {version}\n'
              f'%global receptor_go_version {go_version}\n')
    spec, count = re.subn(
        r'(?m)^Name:', lambda _: header + 'Name:', spec, count=1,
    )
    if count != 1:
        raise ValueError('Cannot safely integrate Receptor: missing Name header.')
    spec, count = re.subn(
        r'(?m)^(Source0:[^\n]*\n)',
        lambda m: m.group(1) + f'Source{source_id}:       receptor-src.tar.gz\n'
        'BuildRequires:  golang >= %{receptor_go_version}\n', spec,
    )
    if count != 1:
        raise ValueError('Cannot safely integrate Receptor: expected one Source0.')
    spec, count = re.subn(
        r'(?m)^(%autosetup[^\n]*\n)',
        lambda m: m.group(1) + f'tar -xzf %{{SOURCE{source_id}}}\n', spec,
    )
    if count != 1:
        raise ValueError('Cannot safely integrate Receptor: expected one %autosetup.')
    return spec


# ---------------------------------------------------------------------------
# AWX
# ---------------------------------------------------------------------------

AWX_SERVICES = {
    # unit name: (description, command)
    'awx-web': ('AWX web service (uWSGI)', '/usr/bin/uwsgi /etc/tower/uwsgi.ini'),
    'awx-daphne': ('AWX websocket service (daphne)',
                   '/usr/bin/daphne -b 127.0.0.1 -p 8051 --websocket_timeout -1 awx.asgi:channel_layer'),
    'awx-dispatcher': ('AWX task dispatcher', '/usr/bin/awx-manage dispatcherd'),
    'awx-callback-receiver': ('AWX callback receiver', '/usr/bin/awx-manage run_callback_receiver'),
    'awx-wsrelay': ('AWX websocket relay', '/usr/bin/awx-manage run_wsrelay'),
    'awx-ws-heartbeat': ('AWX websocket heartbeat', '/usr/bin/awx-manage run_ws_heartbeat'),
    'awx-cache-clear': ('AWX cache clear service', '/usr/bin/awx-manage run_cache_clear'),
    'awx-receptor': ('AWX receptor mesh node', '/usr/bin/receptor --config /etc/receptor/receptor.conf'),
}

_AWX_SETTINGS = """\
# AWX settings, loaded on top of awx/settings/defaults.py.
# Generated by ReqPM - adjust the database settings before starting awx.target.
import platform

with open('/etc/tower/SECRET_KEY', encoding='utf-8') as secret_file:
    SECRET_KEY = secret_file.read().strip()

ALLOWED_HOSTS = ['*']
# CSRF_TRUSTED_ORIGINS = ['https://awx.example.com:8043']

# The UUID of the system, for HA.
SYSTEM_UUID = '00000000-0000-0000-0000-000000000000'
CLUSTER_HOST_ID = platform.node()

DATABASES = {
    'default': {
        'ATOMIC_REQUESTS': True,
        'ENGINE': 'awx.main.db.profiled_pg',
        'NAME': 'awx',
        'USER': 'awx',
        'PASSWORD': 'awx',
        'HOST': 'localhost',
        'PORT': '5432',
    }
}

# Redis must listen on this unix socket (unixsocket/unixsocketperm in redis.conf or
# valkey.conf), and the awx user must be able to access it.
BROKER_URL = 'unix:///var/run/redis/redis.sock'
CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels_redis.core.RedisChannelLayer',
        'CONFIG': {'hosts': [BROKER_URL], 'capacity': 10000, 'group_expiry': 157784760},
    }
}

# Websocket relay between cluster nodes (plain http listener in /etc/nginx/conf.d/awx.conf).
BROADCAST_WEBSOCKET_PORT = 8013
BROADCAST_WEBSOCKET_PROTOCOL = 'http'
BROADCAST_WEBSOCKET_VERIFY_CERT = False

SERVER_EMAIL = 'root@%s' % platform.node()
DEFAULT_FROM_EMAIL = 'awx@%s' % platform.node()
EMAIL_SUBJECT_PREFIX = '[AWX] '
"""

_AWX_UWSGI = """\
[uwsgi]
socket = 127.0.0.1:8050
processes = 5
master = true
vacuum = true
no-orphans = true
lazy-apps = true
manage-script-name = true
master-fifo = /var/lib/awx/awxfifo
max-requests = 1000
buffer-size = 32768
harakiri = 115
harakiri-graceful-timeout = 110
harakiri-graceful-signal = 6
py-call-osafterfork = true
mount = /=awx.wsgi:application
"""

_AWX_NGINX_LOCATIONS = """\
    location /static/ {
        alias /var/lib/awx/public/static/;
    }

    location /assets/ {
        alias /var/lib/awx/public/static/awx/assets/;
    }

    location /locales {
        alias /var/lib/awx/public/static/awx/locales;
    }

    location /favicon.ico {
        alias /var/lib/awx/public/static/media/favicon.ico;
    }

    location ~ ^/(websocket|api/websocket)/ {
        proxy_pass http://awx_daphne;
        proxy_http_version 1.1;
        proxy_buffering off;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Host $http_host;
        proxy_redirect off;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $awx_connection_upgrade;
    }

    location / {
        rewrite ^(.*)$http_host(.*[^/])$ $1$http_host$2/ permanent;
        uwsgi_read_timeout 120s;
        uwsgi_pass awx_uwsgi;
        include /etc/nginx/uwsgi_params;
    }
"""

_AWX_NGINX = f"""\
# AWX web front end. Generated by ReqPM.
map $http_upgrade $awx_connection_upgrade {{
    default upgrade;
    ''      close;
}}

upstream awx_uwsgi {{
    server 127.0.0.1:8050;
}}

upstream awx_daphne {{
    server 127.0.0.1:8051;
}}

# Plain http listener used by the websocket relay between AWX nodes.
server {{
    listen 8013 default_server;
    server_name _;
    keepalive_timeout 65;
    server_tokens off;
    add_header X-Content-Type-Options nosniff;

{_AWX_NGINX_LOCATIONS}}}

server {{
    listen 8043 default_server ssl;
    server_name _;
    keepalive_timeout 65;
    server_tokens off;

    # Self-signed certificate created on installation; replace with your own.
    ssl_certificate /etc/nginx/awx.crt;
    ssl_certificate_key /etc/nginx/awx.key;
    ssl_session_timeout 1d;
    ssl_session_cache shared:AWXSSL:50m;
    ssl_session_tickets off;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers on;

    add_header Strict-Transport-Security max-age=15768000;
    add_header X-Content-Type-Options nosniff;

{_AWX_NGINX_LOCATIONS}}}
"""

_AWX_RECEPTOR = """\
---
# Receptor node for AWX. The node id defaults to the hostname, which must match
# the AWX instance hostname (CLUSTER_HOST_ID).
- node: {}

- log-level: info

# A local backend keeps the mesh running even before any peers are configured.
- tcp-listener:
    bindaddr: 127.0.0.1
    port: 27199

- control-service:
    service: control
    filename: /run/awx-receptor/receptor.sock
    permissions: 0660

- work-command:
    worktype: local
    command: ansible-runner
    params: worker
    allowruntimeparams: true
"""


def _awx_unit(name: str, description: str, command: str) -> str:
    extra = ''
    if name == 'awx-web':
        extra = 'KillSignal=SIGQUIT\n'
    elif name == 'awx-receptor':
        extra = 'RuntimeDirectory=awx-receptor\nRuntimeDirectoryPreserve=yes\n'
    return f"""\
[Unit]
Description={description}
After=network-online.target redis.service valkey.service postgresql.service
Wants=network-online.target
PartOf=awx.target

[Service]
Type=simple
User=awx
Group=awx
WorkingDirectory=/var/lib/awx
ExecStart={command}
Restart=on-failure
RestartSec=5
{extra}
[Install]
WantedBy=awx.target
"""


def awx_extra_sources() -> dict[str, str]:
    """Config files shipped as extra Sources by the AWX template (file name -> content)."""
    files = {
        'awx-settings.py': _AWX_SETTINGS,
        'awx-uwsgi.ini': _AWX_UWSGI,
        'awx-nginx.conf': _AWX_NGINX,
        'awx-receptor.conf': _AWX_RECEPTOR,
    }
    for unit, (description, command) in AWX_SERVICES.items():
        files[f'{unit}.service'] = _awx_unit(unit, description, command)
    wants = ' '.join(f'{unit}.service' for unit in AWX_SERVICES)
    files['awx.target'] = f"""\
[Unit]
Description=AWX services
Wants={wants}
After=network-online.target

[Install]
WantedBy=multi-user.target
"""
    return files


def generate_awx_spec(release, license_str: str, version: str, python_version: str) -> str:
    """Spec building AWX into ``<name>`` (services/config), ``awx-core`` and ``awx-ui``."""
    summary = _escape((release.description or '').strip().splitlines()[0] if release.description else '')
    summary = summary[:200] or 'AWX - Ansible automation controller'
    description = _escape((release.description or '').strip()) or (
        'AWX provides a web-based user interface, REST API and task engine built on top of Ansible.')
    url = release.git_url if release.git_url.startswith(('http://', 'https://')) else 'https://github.com/ansible/awx'
    date = datetime.now().strftime('%a %b %d %Y')
    if license_str in ('', 'Unknown'):
        license_str = 'Apache-2.0'
    sources = list(awx_extra_sources())
    source_lines = ''.join(f"{f'Source{i}:':<16}{name}\n" for i, name in enumerate(sources, start=1))
    idx = {name: i for i, name in enumerate(sources, start=1)}
    units = [f'{unit}.service' for unit in AWX_SERVICES] + ['awx.target']
    unit_install = ''.join(f"install -Dpm 0644 %{{SOURCE{idx[u]}}} %{{buildroot}}%{{_unitdir}}/{u}\n" for u in units)
    unit_list = ' '.join(units)
    unit_files = ''.join(f"%{{_unitdir}}/{u}\n" for u in units)
    with_ui = '1' if release.enable_network else '0'

    return f"""# PEP 440 version handed to setuptools_scm / awx.get_version (the tarball has no .git)
%global pyversion {python_version}
# Build the web UI from ansible-ui with npm (needs network access in mock;
# ReqPM sets this from the release's "Allow network" option)
%global with_ui {with_ui}
%global ui_git_repo https://github.com/ansible/ansible-ui.git
%global ui_git_ref main
%global awx_home /var/lib/awx

Name:           {release.name}
Version:        {version}
Release:        1%{{?dist}}
Summary:        {summary}

License:        {license_str}
URL:            {url}
Source0:        %{{name}}-%{{version}}.tar.gz
{source_lines}
BuildArch:      noarch
BuildRequires:  python3-devel
BuildRequires:  pyproject-rpm-macros
BuildRequires:  python3-pip
BuildRequires:  python3-setuptools
BuildRequires:  python3-wheel
BuildRequires:  systemd-rpm-macros
%if %{{with_ui}}
BuildRequires:  git-core
BuildRequires:  nodejs
BuildRequires:  npm
# collectstatic imports the AWX settings, so the full dependency set is needed
# (psycopg's pure-python backend loads libpq at import time)
BuildRequires:  libpq
BuildRequires:  xmlsec1
BuildRequires:  xmlsec1-openssl
# ReqPM:project-buildrequires-begin
# ReqPM:project-buildrequires-end
%endif

Requires:       awx-core = %{{version}}-%{{release}}
%if %{{with_ui}}
Requires:       awx-ui = %{{version}}-%{{release}}
%endif
Requires:       nginx
Requires:       (redis or valkey)
Requires:       openssl
Recommends:     receptor
Recommends:     postgresql-server
Requires(pre):  shadow-utils
%{{?systemd_requires}}

%description
{description}

This package contains the configuration, systemd services and nginx front end.

%package -n awx-core
Summary:        AWX Python application and awx-manage
Requires:       gettext
Requires:       git-core
Requires:       xmlsec1
Requires:       xmlsec1-openssl
Requires:       libpq
Recommends:     ansible-core
# ReqPM:project-requires-begin
# ReqPM:project-requires-end

%description -n awx-core
The AWX Python application, its Django apps and the awx-manage command.

%if %{{with_ui}}
%package -n awx-ui
Summary:        AWX web user interface and static files
Requires:       awx-core = %{{version}}-%{{release}}

%description -n awx-ui
The AWX web user interface (ansible-ui) and the collected Django static files.
%endif

%prep
%autosetup -n %{{name}}-%{{version}}
# This development marker makes AWX select its development settings.
rm -f awx/devonly.py
echo '%{{pyversion}}' > VERSION

%generate_buildrequires
export SETUPTOOLS_SCM_PRETEND_VERSION=%{{pyversion}}
%pyproject_buildrequires

%build
export SETUPTOOLS_SCM_PRETEND_VERSION=%{{pyversion}}
%if %{{with_ui}}
rm -rf awx/ui/src awx/ui/build
git clone --depth 1 --branch %{{ui_git_ref}} %{{ui_git_repo}} awx/ui/src
pushd awx/ui/src
if [ -f package-lock.json ]; then npm ci --no-audit --no-fund; else npm install --no-audit --no-fund; fi
PUBLIC_PATH=/static/awx/ ROUTE_PREFIX=/ npm run build:awx
mv build/awx/index.html build/awx/index_awx.html
popd
cp -r awx/ui/src/build awx/ui/build
rm -rf awx/ui/src
%endif
%pyproject_wheel

%install
%pyproject_install
%pyproject_save_files awx
%py3_shebang_fix %{{buildroot}}%{{python3_sitelib}}/awx

%if %{{with_ui}}
mkdir -p %{{buildroot}}%{{awx_home}}/public/static
# AWX's default LOGGING writes to /var/log/tower, which does not exist in the
# build root; use a throwaway settings file that skips logging setup.
mkdir -p reqpm-build-settings.d
echo 'LOGGING_CONFIG = None' > reqpm-build-settings.py
AWX_SETTINGS_DIR=$PWD/reqpm-build-settings.d AWX_SETTINGS_FILE=$PWD/reqpm-build-settings.py \\
AWX_MODE=defaults SKIP_SECRET_KEY_CHECK=yes SKIP_PG_VERSION_CHECK=yes \\
AWX_SKIP_CREDENTIAL_TYPES_DISCOVER=yes \\
AWX_STATIC_ROOT=%{{buildroot}}%{{awx_home}}/public/static \\
PYTHONPATH=%{{buildroot}}%{{python3_sitelib}} \\
  %{{python3}} %{{buildroot}}%{{_bindir}}/awx-manage collectstatic --noinput --clear
%endif

install -Dpm 0640 %{{SOURCE{idx['awx-settings.py']}}} %{{buildroot}}%{{_sysconfdir}}/tower/settings.py
install -Dpm 0644 %{{SOURCE{idx['awx-uwsgi.ini']}}} %{{buildroot}}%{{_sysconfdir}}/tower/uwsgi.ini
install -Dpm 0644 %{{SOURCE{idx['awx-nginx.conf']}}} %{{buildroot}}%{{_sysconfdir}}/nginx/conf.d/awx.conf
install -Dpm 0644 %{{SOURCE{idx['awx-receptor.conf']}}} %{{buildroot}}%{{_sysconfdir}}/receptor/receptor.conf
{unit_install}install -d %{{buildroot}}%{{_sysconfdir}}/tower/conf.d
install -d %{{buildroot}}%{{awx_home}}/projects
install -d %{{buildroot}}%{{awx_home}}/job_status
install -d %{{buildroot}}%{{awx_home}}/rsyslog
install -d %{{buildroot}}%{{_localstatedir}}/log/tower

%pre
getent group awx >/dev/null || groupadd -r awx
getent passwd awx >/dev/null || \\
    useradd -r -g awx -d %{{awx_home}} -s /bin/bash -c "AWX service account" awx
exit 0

%post
%systemd_post {unit_list}
if [ ! -s %{{_sysconfdir}}/tower/SECRET_KEY ]; then
    (umask 077; head -c 48 /dev/urandom | base64 > %{{_sysconfdir}}/tower/SECRET_KEY)
    chown root:awx %{{_sysconfdir}}/tower/SECRET_KEY
    chmod 0640 %{{_sysconfdir}}/tower/SECRET_KEY
fi
if [ ! -f %{{_sysconfdir}}/nginx/awx.key ]; then
    openssl req -x509 -nodes -newkey rsa:4096 -days 3650 -subj "/CN=$(hostname)" \\
        -keyout %{{_sysconfdir}}/nginx/awx.key -out %{{_sysconfdir}}/nginx/awx.crt >/dev/null 2>&1 || :
    chmod 0600 %{{_sysconfdir}}/nginx/awx.key 2>/dev/null || :
fi

%preun
%systemd_preun {unit_list}

%postun
%systemd_postun_with_restart {unit_list}

%files
%dir %{{_sysconfdir}}/tower
%dir %{{_sysconfdir}}/tower/conf.d
%attr(0640,root,awx) %config(noreplace) %{{_sysconfdir}}/tower/settings.py
%config(noreplace) %{{_sysconfdir}}/tower/uwsgi.ini
%config(noreplace) %{{_sysconfdir}}/nginx/conf.d/awx.conf
%dir %{{_sysconfdir}}/receptor
%config(noreplace) %{{_sysconfdir}}/receptor/receptor.conf
{unit_files}%dir %attr(0751,awx,awx) %{{awx_home}}
%dir %attr(0750,awx,awx) %{{awx_home}}/projects
%dir %attr(0750,awx,awx) %{{awx_home}}/job_status
%dir %attr(0750,awx,awx) %{{awx_home}}/rsyslog
%dir %attr(0750,awx,awx) %{{_localstatedir}}/log/tower

%files -n awx-core -f %{{pyproject_files}}
%{{_bindir}}/awx-manage

%if %{{with_ui}}
%files -n awx-ui
%{{awx_home}}/public
%endif

%changelog
* {date} ReqPM <reqpm@localhost> - {version}-1
- Release {version} built by ReqPM
"""


def write_extra_sources(release, sources_dir: Path) -> list[str]:
    """Write the template's generated extra sources; returns the file names."""
    if getattr(release, 'spec_template', TEMPLATE_PYTHON) != TEMPLATE_AWX:
        return []
    written = []
    for name, content in awx_extra_sources().items():
        (sources_dir / name).write_text(content)
        written.append(name)
    return written
