#!/usr/bin/env bash
set -Eeuo pipefail
trap 'echo "AWX setup failed at line $LINENO" >&2' ERR

step() { printf '\n==> %s\n' "$*"; }
password_file=/root/reqpm-admin-password
[[ $EUID -eq 0 ]] || { echo "Must run as root" >&2; exit 1; }
[[ -s $password_file && $(stat -c %u "$password_file") == 0 ]] || {
    echo "Missing root-owned admin password file" >&2; exit 1;
}
mode=$(stat -c %a "$password_file")
(( (8#$mode & 077) == 0 )) || { echo "Admin password file must be private" >&2; exit 1; }

step "Checking packaged dependencies"
rpm -q receptor postgresql-server valkey nginx >/dev/null
manager=$(command -v awx-manage)
rpm -qf "$manager" /var/lib/awx/public >/dev/null
service_user=$(systemctl show awx-dispatcher.service -p User --value)
case "$service_user" in
    awx) service_prefix=awx ;;
    taap) service_prefix=taap ;;
    *) echo "Unsupported AWX service account: $service_user" >&2; exit 1 ;;
esac
service_group=$(id -gn "$service_user")
python3 -c 'import logutils'

if [[ ${REQPM_CONTAINER_TEST:-0} == 1 ]]; then
    home=$(getent passwd "$service_user" | cut -d: -f6)
    install -d -o "$service_user" -g "$service_group" "$home/.config/containers"
    printf '[storage]\ndriver = "vfs"\n' > "$home/.config/containers/storage.conf"
    chown "$service_user:$service_group" "$home/.config/containers/storage.conf"
fi

step "Configuring PostgreSQL"
if [[ ! -s /var/lib/pgsql/data/PG_VERSION ]]; then
    postgresql-setup --initdb
fi
systemctl enable --now postgresql
runuser -u postgres -- psql -v ON_ERROR_STOP=1 -Atqc \
    "SELECT 1 FROM pg_roles WHERE rolname='$service_user'" | grep -qx 1 ||
    runuser -u postgres -- createuser "$service_user"
runuser -u postgres -- psql -v ON_ERROR_STOP=1 -Atqc \
    "SELECT 1 FROM pg_database WHERE datname='awx'" | grep -qx 1 ||
    runuser -u postgres -- createdb -O "$service_user" awx
if ! grep -q '^# ReqPM test database socket$' /etc/tower/settings.py; then
    cat >> /etc/tower/settings.py <<PY

# ReqPM test database socket
DATABASES['default'].update(HOST='', PORT='', PASSWORD='', USER='$service_user')
PY
fi

step "Configuring container networking"
if ! command -v pasta >/dev/null; then
    dnf -y install passt
fi
command -v pasta >/dev/null

step "Configuring AWX user session"
awx_uid=$(id -u "$service_user")
loginctl enable-linger "$service_user"
systemctl start "user@${awx_uid}.service"
for _ in {1..30}; do
    [[ -S /run/user/$awx_uid/bus ]] && break
    sleep 1
done
[[ -S /run/user/$awx_uid/bus ]] || {
    echo "AWX user session bus did not start" >&2
    exit 1
}
for service in "$service_prefix-dispatcher" "$service_prefix-receptor"; do
    install -d "/etc/systemd/system/${service}.service.d"
    cat > "/etc/systemd/system/${service}.service.d/reqpm-user-manager.conf" <<EOF
[Unit]
Requires=user@${awx_uid}.service
After=user@${awx_uid}.service
EOF
done

step "Configuring container user namespaces"
python3 - "$service_user" <<'PY'
import pwd
import subprocess
import sys
from pathlib import Path

service_user = sys.argv[1]
account = pwd.getpwnam(service_user)
size = 65536
options = []
for path, owner_id, option in (
    ('/etc/subuid', account.pw_uid, '--add-subuids'),
    ('/etc/subgid', account.pw_uid, '--add-subgids'),
):
    allocations = []
    own = []
    for line in Path(path).read_text().splitlines():
        if not line or line.startswith('#'):
            continue
        owner, start, count = line.split(':')
        allocation = (int(start), int(count))
        allocations.append(allocation)
        if owner in (service_user, str(owner_id)):
            own.append(allocation)
    if own:
        if not any(count >= size for _, count in own):
            raise RuntimeError(f'{path} has no sufficiently large {service_user} allocation')
        continue
    start = 100000
    for used_start, used_count in sorted(allocations):
        if start + size <= used_start:
            break
        start = max(start, used_start + used_count)
    if start + size > 2**32 - 1:
        raise RuntimeError(f'No available subordinate ID range in {path}')
    options.extend((option, f'{start}-{start + size - 1}'))
if options:
    subprocess.run(['usermod', *options, service_user], check=True)
    subprocess.run(
        ['runuser', '-u', service_user, '--', 'env', '-u', 'XDG_RUNTIME_DIR', '-u', 'DBUS_SESSION_BUS_ADDRESS',
         'sh', '-c', 'cd /var/lib/awx && podman system migrate'],
        check=True,
    )
PY
manager=$(runuser -u "$service_user" -- env -u XDG_RUNTIME_DIR -u DBUS_SESSION_BUS_ADDRESS \
    sh -c 'cd /var/lib/awx && podman info --format "{{.Host.CgroupManager}}"')
[[ $manager == systemd ]] || {
    echo "AWX Podman is not using the systemd cgroup manager: $manager" >&2
    exit 1
}

step "Configuring Valkey Unix socket"
usermod -a -G valkey "$service_user"
install -d /etc/systemd/system/valkey.service.d
cat > /etc/systemd/system/valkey.service.d/reqpm-awx.conf <<'EOF'
[Service]
RuntimeDirectory=valkey redis
EOF
sed -i -E '/^[[:space:]]*(unixsocket|unixsocketperm)[[:space:]]/d' /etc/valkey/valkey.conf
printf '\nunixsocket /var/run/redis/redis.sock\nunixsocketperm 770\n' >> /etc/valkey/valkey.conf
systemctl daemon-reload
systemctl enable valkey
systemctl restart valkey
test -S /var/run/redis/redis.sock
runuser -u "$service_user" -- valkey-cli -s /var/run/redis/redis.sock ping | grep -qx PONG

step "Migrating AWX and provisioning instance"
chown -R "$service_user:$service_group" /var/log/tower
runuser -u "$service_user" -- awx-manage migrate --noinput
runuser -u "$service_user" -- awx-manage provision_instance --hostname "$(hostname)" --node_type hybrid
runuser -u "$service_user" -- awx-manage register_queue --queuename default --hostnames "$(hostname)"
runuser -u "$service_user" -- awx-manage register_queue --queuename controlplane --hostnames "$(hostname)"
runuser -u "$service_user" -- awx-manage register_default_execution_environments
runuser -u "$service_user" -- awx-manage shell -c \
    "from django.conf import settings; settings.DEFAULT_CONTAINER_RUN_OPTIONS = ['--network', 'pasta']; assert settings.DEFAULT_CONTAINER_RUN_OPTIONS == ['--network', 'pasta']" \
    >/dev/null
runuser -u "$service_user" -- awx-manage shell -c \
    'from django.conf import settings; from awx.main.models import InstanceGroup; from awx.main.utils.execution_environments import get_control_plane_execution_environment; import socket; g=InstanceGroup.objects.get(name=settings.DEFAULT_CONTROL_PLANE_QUEUE_NAME); assert g.instances.filter(hostname=socket.gethostname()).exists(), "Control-plane node is not registered"; assert get_control_plane_execution_environment(), "Control-plane execution environment is not registered"' \
    >/dev/null
runuser -u "$service_user" -- awx-manage shell <<'PY'
from django.db import transaction
from awx.main.models import ExecutionEnvironment, Organization

with transaction.atomic():
    org, _ = Organization.objects.get_or_create(name='Test')
    existing = ExecutionEnvironment.objects.filter(name='AWX-EE').first()
    fallback = ExecutionEnvironment.objects.filter(name='Test AWX-EE', organization=org).exists()
    name = 'Test AWX-EE' if fallback or (existing and existing.organization_id != org.pk) else 'AWX-EE'
    ee, _ = ExecutionEnvironment.objects.get_or_create(
        name=name,
        defaults={'organization': org, 'image': 'quay.io/ansible/awx-ee:latest', 'pull': 'always'},
    )
    if ee.organization_id != org.pk or ee.image != 'quay.io/ansible/awx-ee:latest' or ee.pull != 'always':
        raise RuntimeError('Existing Test organization AWX-EE has different settings')
    if org.default_environment_id is None:
        org.default_environment = ee
        org.save(update_fields=['default_environment'])
    elif org.default_environment_id != ee.pk:
        raise RuntimeError('Test organization already has a different default execution environment')
    print('Test organization and its default execution environment are ready')
PY
cat "$password_file" | runuser -u "$service_user" -- awx-manage shell -c \
    'import sys; from django.contrib.auth import get_user_model; p=sys.stdin.read().rstrip("\r\n"); assert p; u,_=get_user_model().objects.get_or_create(username="admin", defaults={"is_staff":True,"is_superuser":True}); u.is_staff=True; u.is_superuser=True; u.is_active=True; u.set_password(p); u.save()' \
    >/dev/null

step "Starting AWX and nginx"
# nginx needs traversal to public assets, not access to AWX's private directories.
chmod o+x /var/lib/awx
if command -v getenforce >/dev/null && [[ $(getenforce) == Enforcing ]]; then
    if ! command -v semanage >/dev/null; then
        dnf -y install policycoreutils-python-utils
    fi
    setsebool -P httpd_can_network_connect on
    semanage fcontext -a -t httpd_sys_content_t '/var/lib/awx/public(/.*)?' 2>/dev/null ||
        semanage fcontext -m -t httpd_sys_content_t '/var/lib/awx/public(/.*)?'
    for port in 8013 8043; do
        semanage port -a -t http_port_t -p tcp "$port" 2>/dev/null ||
            semanage port -m -t http_port_t -p tcp "$port"
    done
    restorecon -RF /var/lib/awx/public /etc/nginx /run/redis
fi
nginx -t
services=("$service_prefix-web" "$service_prefix-daphne" "$service_prefix-dispatcher"
          "$service_prefix-callback-receiver" "$service_prefix-wsrelay"
          "$service_prefix-ws-heartbeat" "$service_prefix-cache-clear" "$service_prefix-receptor" nginx)
checked_services=(postgresql valkey "${services[@]}")
systemctl enable "$service_prefix.target" nginx
systemctl restart "${services[@]}"
for _ in {1..6}; do
    sleep 5
    for service in "${checked_services[@]}"; do
        systemctl is-active --quiet "$service" || {
            echo "Service $service is not active" >&2
            systemctl status "$service" --no-pager -l >&2 || :
            exit 1
        }
    done
done
for service in "${checked_services[@]}"; do
    [[ $(systemctl show "$service" -p NRestarts --value) == 0 ]] || {
        echo "Service $service restarted during the stability check" >&2
        systemctl status "$service" --no-pager -l >&2 || :
        exit 1
    }
done

step "Checking HTTPS API, UI, and authenticated login"
python3 - "$password_file" <<'PY'
import http.cookiejar
from html.parser import HTMLParser
import json
import ssl
import sys
import urllib.parse
import urllib.request

base = 'https://127.0.0.1:8043'
jar = http.cookiejar.CookieJar()
client = urllib.request.build_opener(
    urllib.request.HTTPSHandler(context=ssl._create_unverified_context()),
    urllib.request.HTTPCookieProcessor(jar),
)
with client.open(base + '/api/v2/ping/', timeout=20) as response:
    assert response.status == 200 and isinstance(json.load(response), dict)
with client.open(base + '/', timeout=20) as response:
    html = response.read()
    assert response.status == 200 and b'<html' in html.lower()

class UIAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.assets = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script' and attrs.get('src'):
            self.assets.append((attrs['src'], 'javascript'))
        if tag == 'link' and attrs.get('rel') == 'stylesheet' and attrs.get('href'):
            self.assets.append((attrs['href'], 'text/css'))

parser = UIAssets()
parser.feed(html.decode())
assert parser.assets, 'AWX UI has no JavaScript or stylesheet assets'
parser.assets.append(('/assets/awx-logo.svg', 'image/svg+xml'))
for path, content_type in parser.assets:
    url = urllib.parse.urljoin(base, path)
    assert urllib.parse.urlsplit(url).netloc == urllib.parse.urlsplit(base).netloc, url
    with client.open(url, timeout=20) as response:
        assert response.status == 200 and content_type in response.headers.get('Content-Type', ''), url
        assert response.read().strip(), f'Empty AWX UI asset: {url}'
print(f'AWX UI assets passed ({len(parser.assets)} JavaScript/stylesheet/logo files)')
with client.open(base + '/api/login/', timeout=20) as response:
    assert response.status == 200
csrf = next(cookie.value for cookie in jar if cookie.name == 'csrftoken')
with open(sys.argv[1], encoding='utf-8') as file:
    password = file.read().rstrip('\r\n')
data = urllib.parse.urlencode({'username': 'admin', 'password': password, 'csrfmiddlewaretoken': csrf}).encode()
request = urllib.request.Request(base + '/api/login/', data=data, headers={'Referer': base + '/api/login/'})
with client.open(request, timeout=20) as response:
    assert response.status == 200
with client.open(base + '/api/v2/me/', timeout=20) as response:
    assert json.load(response)['results'][0]['username'] == 'admin'
PY
echo "AWX setup and runtime checks passed"
