"""
Release templates defined by a release resources repository.

The repository describes its templates in ``reqpm.yaml``::

    templates:
      myapp:
        label: My application
        description: Shown in the release form
        spec: myapp.spec              # release "Spec path" overrides this
        render:                       # populated before source archiving
          myapp.spec.in: myapp.spec
          myapp.service.in: myapp.service
        requires_network: true        # shown as a hint in the release form
        parameters:
          component_ref: {label: Component git ref, help: Blank means latest, default: ''}
        prepare:                      # runs in a mock chroot with network before the SRPM
          script: reqpm/prepare.sh
          packages: [git-core]
        test:                         # optional; without it the release cannot be tested
          rhel_version: '10'          # the EL build that is tested (default 10)
          script: reqpm/test.sh       # optional; without it only installation is checked
          web:                        # optional; for applications with an HTTPS interface
            port: 8043
            health_path: /ping
            username: admin           # password: /root/reqpm-admin-password
          vm:                         # libvirt tests; all optional
            cpus: 2
            memory_gb: 4
            disk_gb: 30
            image_url: https://...    # cloud-init qcow2 image, with its image_sha256
            image_sha256: ...
          container:                  # OpenShift tests; all optional
            image: ...                # systemd init image with its repositories configured
            memory_gb: 8

The test script runs as root on the machine the release was installed on, with
``REQPM_CONTAINER_TEST=1`` in a container. Images left out are the ReqPM
instance's EL10 defaults; other EL versions must name both.

The prepare script gets ``REQPM_OUTPUT``, ``REQPM_RESOURCES`` (a copy of the
repository), ``REQPM_VERSION`` and ``REQPM_PARAM_<NAME>`` variables. Files it
writes to ``$REQPM_OUTPUT`` become extra RPM sources, except:

* ``reqpm-macros``: ``name value`` lines; each updates ``%global name`` in the spec.
* ``reqpm-info``: ``Label: value`` lines shown in the build history.
"""
from __future__ import annotations

import re
from pathlib import Path

import yaml

MANIFEST = 'reqpm.yaml'
DEFAULT_TEST_RHEL_VERSION = '10'
_KEY_RE = re.compile(r'^[a-z0-9][a-z0-9_.-]{0,99}$')
PARAMETER_RE = re.compile(r'^[a-z][a-z0-9_]{0,63}$')
_PACKAGE_RE = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9_.+-]*$')


class TemplateError(Exception):
    """The release resources manifest is invalid."""


def _mapping(value, what: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TemplateError(f'{what} must be a mapping.')
    return value


def _repo_file(checkout: Path, value, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise TemplateError(f'{what} must be a path inside the repository.')
    path = (checkout / value).resolve()
    if checkout.resolve() not in path.parents or not path.is_file():
        raise TemplateError(f'{what}: "{value}" is not a file in the repository.')
    return value


def _options(value, what: str, allowed: set[str]) -> dict:
    options = _mapping(value, what)
    unknown = sorted(str(key) for key in set(options) - allowed)
    if unknown:
        raise TemplateError(f'{what}: unknown setting(s) {", ".join(unknown)}.')
    return options


def _number(options: dict, key: str, default: int, maximum: int, what: str) -> int:
    value = options.get(key, default)
    if type(value) is not int or not 1 <= value <= maximum:
        raise TemplateError(f'{what} {key} must be a number from 1 to {maximum}.')
    return value


def _test(checkout: Path, data, where: str) -> dict:
    what = f'{where} test'
    test = _options(data, what, {'script', 'rhel_version', 'web', 'vm', 'container'})
    rhel_version = str(test.get('rhel_version') or DEFAULT_TEST_RHEL_VERSION)
    if not re.match(r'^[0-9]{1,2}$', rhel_version):
        raise TemplateError(f'{what} rhel_version must be a major EL version.')
    result = {
        'rhel_version': rhel_version,
        'script': _repo_file(checkout, test['script'], f'{what} script') if test.get('script') else '',
        'web': None,
    }

    web = _options(test.get('web'), f'{what} web', {'port', 'health_path', 'username'})
    if web:
        health_path = str(web.get('health_path') or '/')
        if not re.match(r'^/[A-Za-z0-9._~/?=&%-]*$', health_path):
            raise TemplateError(f'{what} web health_path must be a URL path.')
        if 'port' not in web:
            raise TemplateError(f'{what} web needs a port.')
        result['web'] = {
            'port': _number(web, 'port', 0, 65535, f'{what} web'),
            'health_path': health_path,
            'username': str(web.get('username') or 'admin'),
        }

    vm = _options(test.get('vm'), f'{what} vm',
                  {'image_url', 'image_sha256', 'cpus', 'memory_gb', 'disk_gb'})
    url, digest = str(vm.get('image_url') or ''), str(vm.get('image_sha256') or '')
    if url or digest:
        if not url.startswith('https://') or not re.match(r'^[0-9a-f]{64}$', digest):
            raise TemplateError(f'{what} vm needs both an https image_url and its image_sha256.')
    result['vm'] = {
        'image_url': url,
        'image_sha256': digest,
        'cpus': _number(vm, 'cpus', 2, 16, f'{what} vm'),
        'memory_gb': _number(vm, 'memory_gb', 4, 64, f'{what} vm'),
        'disk_gb': _number(vm, 'disk_gb', 30, 500, f'{what} vm'),
    }

    container = _options(test.get('container'), f'{what} container', {'image', 'memory_gb'})
    image = str(container.get('image') or '')
    if image and not re.match(r'^[A-Za-z0-9][A-Za-z0-9._/:@-]*$', image):
        raise TemplateError(f'{what} container image is not a valid image reference.')
    result['container'] = {
        'image': image,
        'memory_gb': _number(container, 'memory_gb', 8, 64, f'{what} container'),
    }
    # The instance's default images are for one EL release only.
    if rhel_version != DEFAULT_TEST_RHEL_VERSION and not (url and image):
        raise TemplateError(f'{what}: EL{rhel_version} needs its own vm image_url and container image.')
    return result


def test_config(build) -> dict | None:
    """The test environment of a build, if its template defines one for its EL version."""
    config = (build.template or {}).get('test')
    if config and config.get('rhel_version') == str(build.rhel_version):
        return config
    return None


def _template(checkout: Path, key: str, data: dict) -> dict:
    where = f'Template "{key}"'
    template = {
        'key': key,
        'label': str(data.get('label') or key),
        'description': str(data.get('description') or ''),
        'spec': '',
        'requires_network': bool(data.get('requires_network')),
        'parameters': [],
        'prepare': None,
        'test': None,
        'render': {},
        'values': _mapping(data.get('values'), f'{where} values'),
    }
    if not all(isinstance(name, str) and PARAMETER_RE.fullmatch(name)
               and isinstance(value, (str, int, float, bool))
               for name, value in template['values'].items()):
        raise TemplateError(f'{where}: values must map valid parameter names to scalar values.')
    for source, target in _mapping(data.get('render'), f'{where} render').items():
        _repo_file(checkout, source, f'{where} render source')
        if not isinstance(target, str) or not target or Path(target).is_absolute() or '..' in Path(target).parts:
            raise TemplateError(f'{where}: render destinations must be relative repository paths.')
        destination = (checkout / target).resolve()
        if checkout.resolve() not in destination.parents or destination.exists():
            raise TemplateError(f'{where}: render destination "{target}" must be a new repository file.')
        if target in template['render'].values():
            raise TemplateError(f'{where}: duplicate render destination "{target}".')
        template['render'][source] = target
    if data.get('spec'):
        template['spec'] = (
            data['spec'] if data['spec'] in template['render'].values()
            else _repo_file(checkout, data['spec'], f'{where} spec')
        )
    for name, options in _mapping(data.get('parameters'), f'{where} parameters').items():
        if not isinstance(name, str) or not PARAMETER_RE.match(name):
            raise TemplateError(f'{where}: invalid parameter name "{name}" (use a-z, 0-9 and _).')
        options = _mapping(options, f'{where} parameter {name}')
        pattern = str(options.get('pattern') or '')
        try:
            re.compile(pattern)
        except re.error as exc:
            raise TemplateError(f'{where} parameter {name}: invalid validation pattern.') from exc
        template['parameters'].append({
            'name': name,
            'label': str(options.get('label') or name),
            'help': str(options.get('help') or ''),
            'default': str(options.get('default') or ''),
            'pattern': pattern,
        })
    prepare = _mapping(data.get('prepare'), f'{where} prepare')
    if prepare:
        packages = prepare.get('packages') or []
        if not isinstance(packages, list) or not all(
                isinstance(name, str) and _PACKAGE_RE.match(name) for name in packages):
            raise TemplateError(f'{where} prepare packages must be a list of package names.')
        template['prepare'] = {
            'script': _repo_file(checkout, prepare.get('script'), f'{where} prepare script'),
            'packages': packages,
        }
    if data.get('test') is not None:
        template['test'] = _test(checkout, data['test'], where)
    return template


def load_templates(checkout: Path) -> dict[str, dict]:
    """Templates of a resources checkout, keyed by name; empty without a manifest."""
    path = checkout / MANIFEST
    if not path.exists():
        return {}
    if path.is_symlink():
        raise TemplateError(f'{MANIFEST} must not be a symbolic link.')
    try:
        data = yaml.safe_load(path.read_text())
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise TemplateError(f'Cannot read {MANIFEST}: {exc}') from exc
    templates = _mapping(_mapping(data, MANIFEST).get('templates'), f'{MANIFEST} templates')
    result = {}
    for key, value in templates.items():
        if not isinstance(key, str) or not _KEY_RE.match(key) or key == 'python':
            raise TemplateError(f'Invalid template name "{key}" in {MANIFEST}.')
        result[key] = _template(checkout, key, _mapping(value, f'Template "{key}"'))
    return result


def select_template(templates: dict[str, dict], key: str) -> dict | None:
    """The template ``key``; without a key, the only one there is."""
    if key:
        if key not in templates:
            raise TemplateError(f'Template "{key}" is not defined in {MANIFEST} of the release resources.')
        return templates[key]
    if len(templates) > 1:
        raise TemplateError(f'Select a template; the release resources define: {", ".join(templates)}')
    return next(iter(templates.values()), None)


def snapshot(checkout: Path, template: dict, values: dict) -> dict:
    """Everything a later build or test needs, independent of the checkout."""
    result = {
        'key': template['key'],
        'label': template['label'],
        'parameters': {p['name']: str(values.get(p['name']) or p['default']).strip()
                       for p in template['parameters']},
        'prepare': None,
        'test': None,
    }
    for parameter in template['parameters']:
        if parameter['pattern'] and not re.fullmatch(
                parameter['pattern'], result['parameters'][parameter['name']]):
            raise TemplateError(f'Invalid value for template parameter "{parameter["name"]}".')
    for step in ('prepare', 'test'):
        if template[step] is not None:
            script = template[step]['script']
            result[step] = {**template[step], 'script': (checkout / script).read_text() if script else ''}
    return result


def render_resources(checkout: Path, template: dict, context: dict[str, str]) -> None:
    """Expand explicit @REQPM_...@ placeholders without interpreting template code."""
    placeholder = re.compile(r'@REQPM_[A-Z0-9_]+@')
    rendered = {}
    for source, target in template['render'].items():
        text = (checkout / source).read_text()

        def replace(match):
            name = match.group()[1:-1]
            if name not in context:
                raise TemplateError(f'{source}: undefined template value "{name}".')
            return str(context[name])

        rendered[target] = placeholder.sub(replace, text)
        if '@REQPM_' in rendered[target]:
            raise TemplateError(f'{source}: unresolved or malformed template placeholder.')
    for target, text in rendered.items():
        destination = checkout / target
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(text)
