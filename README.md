# ReqPM - Python Requirements to RPM Package Manager

**Current version:** 0.1.0

ReqPM is a comprehensive build system for creating RPM packages from Python projects with requirements files. It automates the process of building a Python project and all its dependencies as RPM packages for different RHEL versions.

## Application Releases

Run the release wrapper from a clean `main` or `master` checkout:

```bash
./release.sh --dry-run          # Preview a patch release without making changes
./release.sh                    # Bump the patch version
./release.sh --minor            # Bump the minor version
./release.sh --major            # Bump the major version
./release.sh --version 2.0.0    # Choose an explicit X.Y.Z version
./release.sh --help
```

The wrapper uses the project's virtualenv Python when available. It updates
[application version metadata](frontend/version.json) and this README, creates
a release commit and annotated `vX.Y.Z` tag, then pushes both atomically to
`origin`. Existing local or remote tags and uncommitted changes block a release.
Dry runs perform read-only checks, including checking remote tags, but do not
change files, commits or tags.

The sidebar shows this application version beneath the ReqPM logo; the build
date is available on hover. The metadata lives inside the frontend build
context so Git-sourced OpenShift frontend builds include it automatically.
Rebuild and deploy the application images after releasing; the script does not
deploy or change the RPM application releases managed inside ReqPM.

## Features

- **Git Integration**: Pull Python projects directly from Git repositories
- **Dependency Resolution**: Automatically analyze requirements.txt and build dependency trees
- **Multi-Platform Builds**: Build for different RHEL versions simultaneously
- **Build Queue Management**: Intelligent build scheduling based on dependency order
- **Spec File Management**: Edit and version control spec files
- **Repository Publishing**: Automatic YUM/DNF repository creation and publishing
- **Releases**: Build applications (e.g. AWX) from git into RPMs against a project's packages and publish a complete repository
- **Web Interface**: Modern React UI for monitoring builds and managing projects
- **REST API**: Full API for automation and integration
- **JWT Authentication**: Secure API access with token-based auth

## Screenshots

### Dashboard
![Dashboard](screenshots/dashboard.png)

### Projects
![Projects](screenshots/projects.png)

### Project Detail
![Project detail](screenshots/project-detail.png)

Recorded circular dependencies appear on the project overview, including build
and runtime links. Where a verified fix is available, review its spec diff
before applying it and queuing a rebuild. Applying a fix replaces the affected
build dependency and removes old build artifacts, but preserves sources.
Other dependencies may still need resolving after the cycle is broken.
The current automatic rule covers the verified `python-sbom-backend` 0.1.1
source when a compatible `flit-core` is already built; other cycles require
manual investigation.

### Dependency Map
Interactive graph of direct and transitive dependencies, colored by build state.

![Dependency map](screenshots/dependency-map.png)

### Packages
![Packages](screenshots/packages.png)

### Package Detail
![Package detail](screenshots/package-detail.png)

Every successful build of a package gets the next build number, which becomes
the release of its RPMs (`python3-foo-1.2.3-4.el10` is build 4), so a newer
build always replaces an installed one. ReqPM sets it when building; the number
in the spec's `Release` tag is not used, and a failed build does not use up a
number. The RPMs of the last three successful builds stay in the project
repository while the package is only rebuilt. They are removed when its builds
become invalid: when its version, source or extras change, or when the version
of a package it depends on changes.

### Blocked Package
Packages waiting on dependencies show exactly which packages (and version constraints) are blocking them.

![Package blocked by dependencies](screenshots/package-blocked.png)

Source downloads are published only after the archive is complete and verified.
**Fetch Source** reuses valid downloads and retries invalid archives; builds
verify source archives again before staging them.

Named Git requirements such as `demo[feature] @ git+https://example.com/demo.git@devel`
use the Git repository rather than PyPI. The requested extras are enabled on
import. Fetching or rebuilding resolves the ref again; each build records its
commit and source archive checksum. A missing ref or unsupported metadata stops
the import instead of substituting a PyPI release. Git submodules and dynamic
metadata other than supported setuptools file dependencies and setuptools-scm
versions are not supported. Direct URL dependencies in package metadata must
already be imported from the same source; they are never substituted with PyPI.

### Package Dependencies
Both the packages a package depends on and the packages that require it.

After a successful build, package details also show each binary RPM's file
list, runtime requirements and provides as reported by `rpm`. Older builds
show this information after they are rebuilt.

Generated dependency RPM names use one `python3-` prefix: for example,
`python-yaml` becomes `python3-yaml`, while `gitpython` becomes
`python3-gitpython`. PyPI distribution names and `python3dist(...)`
requirements retain their original names.
For the verified `setuptools-scm` 9.2.2 build on EL10, ReqPM also adds the
compatible distro package names and TOML-extra provides automatically; this
rule is not applied to other versions or EL targets.
Use **Recalculate dependencies** to refresh runtime dependencies from PyPI and
clear recorded build dependencies. They will be rediscovered on the next build;
any build waiting on dependencies is cancelled. Package records and build history
are retained.

![Package dependencies](screenshots/package-dependencies.png)

### AI Conversations
History of AI fix proposals, the actions applied to the spec file, and feedback.

![AI conversations](screenshots/ai-conversations.png)

### AI Fixer
![AI fixer](screenshots/ai-fixer.png)

### Tasks
![Tasks](screenshots/tasks.png)

### Settings
![Settings](screenshots/settings.png)

## Architecture

- **Backend**: Django 5.0 + Django REST Framework 3.14
- **Frontend**: React 18 + Vite + Tailwind CSS
- **Task Queue**: Celery with Redis
- **Database**: SQLite (dev) / MariaDB (production)
- **Build System**: Mock (pluggable architecture for other systems)
- **Repository Management**: createrepo_c

## Quick Start

### Prerequisites

- Python 3.9+
- Node.js 18+ (for frontend)
- Redis
- **Mock** (for building RPMs - see [Mock Setup Guide](docs/MOCK_SETUP.md))
- createrepo_c
- Git

### Installation

```bash
# Clone the repository
git clone <your-repo-url>
cd ReqPM

# Backend Setup
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt

# Create .env file from example
cp .env.example .env

# Run migrations
python manage.py migrate

# Create superuser
python manage.py createsuperuser

# Frontend Setup
cd frontend
npm install
cp .env.example .env
cd ..
```

### Setting Up Mock (Required for Building RPMs)

Mock is required for building RPM packages.

**On RHEL/Fedora/CentOS:**
```bash
# Install Mock
sudo dnf install mock

# Add your user to the mock group
sudo usermod -a -G mock $USER

# Log out and log back in for group membership to take effect
```

**On Ubuntu/Debian:**
```bash
# Quick install from pre-built .deb package
./scripts/install-mock-deb.sh

# Or build the .deb package yourself
./scripts/build-mock-deb.sh
sudo dpkg -i build/mock-deb/output/mock_*.deb
sudo apt-get install -f
sudo usermod -a -G mock $USER

# Log out and log back in for group membership to take effect
```

**Important**: Builds will fail until Mock is properly installed and configured.

For detailed setup instructions, see:
- RHEL/Fedora: **[docs/MOCK_SETUP.md](docs/MOCK_SETUP.md)**
- Ubuntu/Debian: **[docs/MOCK_SETUP_UBUNTU.md](docs/MOCK_SETUP_UBUNTU.md)**

### Setting Up GPG Keys (Recommended)

ReqPM includes automatic GPG key management to prevent build failures due to outdated keys:

```bash
# Initialize GPG keys
./scripts/setup-gpg-keys.sh
```

This will:
- Download the latest GPG keys from [distribution-gpg-keys](https://github.com/rpm-software-management/distribution-gpg-keys)
- Install them to `/usr/share/distribution-gpg-keys/`
- Enable automatic updates (every 12 hours)

**Note**: GPG keys are automatically updated before builds if older than 7 days, so this step is optional but recommended to avoid delays during first builds.

See **[docs/GPG_KEY_MANAGEMENT.md](docs/GPG_KEY_MANAGEMENT.md)** for details.

### Running the Application

Use the provided control script to manage all services:

```bash
# Start all services (Redis, Django, Celery workers, Celery beat, Frontend)
./reqpm.sh start-all

# Check status
./reqpm.sh status

# View logs
./reqpm.sh logs all          # All services
./reqpm.sh logs frontend     # Frontend only

# Stop all services
./reqpm.sh stop-all

# Restart all services
./reqpm.sh restart-all
```

Or start services individually:

```bash
# Backend services
./reqpm.sh start-redis
./reqpm.sh start-django
./reqpm.sh start-celery          # Build worker (RPM builds only, `builds` queue)
./reqpm.sh start celery-tasks    # Tasks worker (fetching, spec generation, etc.)
./reqpm.sh start celery-ai       # Dedicated AI fixes and conversation replies
./reqpm.sh start-beat

# Extra build machine for an OpenShift deployment (see docs/REMOTE_BUILDERS.md)
./reqpm.sh start-builders -b 2 -s https://reqpm.example
```

Celery work is split across four workers so that long RPM builds never block
other work:

| Worker | Queue | Concurrency | Handles |
|--------|-------|-------------|---------|
| `celery` (builds) | `builds` | Settings → Celery Worker Concurrency | RPM builds |
| `celery-tasks` | `celery` | `CELERY_TASKS_CONCURRENCY` (default 2) | Source fetching, spec generation, monitoring, everything else |
| `celery-ai` | `ai` | Settings → AI Fix Worker Concurrency (default 2) | AI fixes and conversation replies |
| `celery-projects` | `projects` | 1 | Project clone/resolve/sync |

Fetching and spec generation use their own slot pool (`MAX_CONCURRENT_TASKS`,
default 2), separate from build slots.
AI model requests release their build slot and queue a rebuild after a successful
fix. Build and AI process counts are independent; use **Reload Workers** after
changing either concurrency setting. The separate AI maximum-concurrent-request
setting still limits calls to the model.

```bash

# Frontend
./reqpm.sh start-frontend
./reqpm.sh stop-frontend
```

The application will be available at:
- **Frontend**: http://localhost:5173
- **Backend API**: http://localhost:8000/api
- **API Documentation**: http://localhost:8000/api/docs/

# Create superuser
python manage.py createsuperuser

# Start development server
python manage.py runserver

# In other terminals, start the Celery workers
celery -A backend.reqpm worker -l info -Q builds --hostname=builds@%h
celery -A backend.reqpm worker -l info -Q celery --concurrency=2 --hostname=tasks@%h
celery -A backend.reqpm worker -l info -Q ai --concurrency=2 --hostname=ai@%h
celery -A backend.reqpm worker -l info -Q projects --concurrency=1 --hostname=projects@%h

# In another terminal, start Celery beat (for scheduled tasks)
celery -A reqpm beat -l info
```

## Sharing AI Fixer Knowledge

The AI fixer learns from rated fixes and lessons you teach it. You can export this
knowledge to a portable JSON file and import it on another ReqPM instance.

- **UI**: AI Fixer Activity page → **Export Knowledge** (anyone) / **Import Knowledge** (admins).
- **API**: `GET /api/settings/ai_knowledge_export/?include_unverified=1` and
  `POST /api/settings/ai_knowledge_import/` (multipart `file` or a JSON body).
- **CLI**:

```bash
python manage.py ai_knowledge export -o knowledge.json [--include-unverified]
python manage.py ai_knowledge import knowledge.json
```

Imports are idempotent: entries are matched by fingerprint and updated in place.

## Releases

A release builds an application from its git source into RPMs, using one of your
projects as the provider of build and runtime dependencies, and publishes a
repository containing the release RPMs **plus every completed package of that project**.

1. **Releases → New release**: give it an RPM name (e.g. `awx`), the dependency
   project, the git URL (e.g. `https://github.com/ansible/awx.git`) and a version
   and/or git ref (`v24.6.1` → version `24.6.1`). A branch ref such as `devel`
   becomes a snapshot version from the source's version and the commit, e.g.
   `24.6.1^20261120gitf323b9a`.
2. Optionally configure **Release resources** (Git repository, ref and spec path),
   such as a TAAP repository holding its spec, logos, configs and build helpers.
   This expands the former *Spec repository* option; existing saved repositories
   and API fields (`spec_repo_url`, `spec_repo_ref`, `spec_path`) remain compatible.
   These settings can also be edited on the release details page while no build
   is running. Commit resources before building: only committed Git contents are
   cloned. Files next to the spec are copied as individual RPM extra sources.
   The full repository (excluding `.git`) is also archived as the reserved
   `release-resources.tar.gz`, containing a `release-resources/` directory, for
   specs needing nested assets. Reference it with a `SourceN` entry and extract
   `%{SOURCEN}` during `%prep`. Symlinks and special files are rejected.
   **Fresh spec** loads the repository spec; builds retain the current saved
   spec and its manual/AI fixes while refreshing resource files. **Update spec**
   loads only the repository spec's dependency headers. Neither starts a build.
   Without one, ReqPM generates a generic pyproject-based spec with the
   application package and a `python3-<name>` subpackage. Anything more specific
   to an application belongs in its resource repository, as a
   [release template](#release-templates).
3. **Build** clones the source, creates `<name>-<version>.tar.gz` and builds it in
   mock against the project's local repository. Network access inside mock is off
   unless *Allow network access* is enabled on the release.
4. Failures go through the normal rule-based and AI fixers. **Spec, logs & fixes**
   opens the backing package page, where you can edit the spec, read logs and
   rate fixes. The release page also shows package headers from the current spec;
   literal header lines can be added, edited and removed without rewriting the rest
   of the spec. Repeated headers such as `Requires` and `Recommends` are grouped
   per package. Managed, conditional and macro-based fields are read-only there;
   use the raw spec editor for those and other advanced changes. Saved edits apply
   to the next build.
5. On success the repository is assembled under
   `BUILD_DIR/releases/<id>/repo/<version>/el<N>/` (with a `latest` symlink),
   indexed with `createrepo_c` and registered as repository `release-<name>` on
   the project. Python requirements of the release that nothing in the
   repository provides are listed on the release page; when the dependency
   project later builds one of them, it is added to the repository. The
   repository of a version keeps the RPMs of that version's last three
   successful builds, and earlier versions keep their own repositories.

**New version** bumps the version/ref and rebuilds while keeping the current
spec, including fixes; only `Version`, `Release` and the changelog change.
**Fresh spec** discards the spec and starts over. **Update spec**
keeps the spec but takes the dependency headers (`Requires`, `BuildRequires`,
`Recommends`, `Suggests`, `Supplements`, `Enhances`, `Conflicts`,
`BuildConflicts`, `Obsoletes` and `Provides`) of each package from a fresh
spec, replacing dependency lines edited by hand; packages that only one of the
two specs has are left alone. Both only change the spec; use **Build**
afterwards. Every build is kept in the build history.

Install from the repository with the downloadable `.repo` file, or point dnf at
`/api/releases/<id>/repo/latest/el<N>/`. That endpoint requires authentication unless
*Serve the repository without authentication* is enabled for the release.

### Release templates

A release resources repository describes how its application is built and tested
in `reqpm.yaml`. Enter the repository on the release and its templates appear in
the **Template** field, with their parameters. A single template is selected
automatically. ReqPM itself only ships the generic Python template.

```yaml
templates:
  myapp:
    label: My application
    description: Shown in the release form
    spec: myapp.spec              # the release's "Spec path" overrides this
    render:
      myapp.spec.in: myapp.spec
      myapp.service.in: myapp.service
    values: {service_user: myapp}  # repository-owned template defaults
    requires_network: true        # shown as a hint in the release form
    parameters:
      component_ref: {label: Component git ref, help: Blank means latest, default: ''}
    prepare:                      # optional
      script: reqpm/prepare.sh
      packages: [git-core]
    test:                         # optional, see "Testing a release"
      script: reqpm/test.sh
      web: {port: 8443, health_path: /ping, username: admin}
```

The optional `render` mapping creates files from templates during source
preparation, before the resource archive and SRPM are created. Destinations must
be new files inside the repository. Templates use literal `@REQPM_NAME@`,
`@REQPM_VERSION@`, `@REQPM_PYTHON_VERSION@`, `@REQPM_GIT_URL@`,
`@REQPM_WITH_UI@`, `@REQPM_CHANGELOG_DATE@`, `@REQPM_VALUE_<NAME>@` (from
`values`) and `@REQPM_PARAM_<NAME>@` (selected parameters). Unknown placeholders
fail the build; template code is never executed. Parameters may declare a
`pattern` regular expression, checked against their complete selected value.
Rendered specs still preserve saved manual/AI fixes on normal builds; use
**Fresh spec build** to adopt changed template structure or macros.

The prepare script runs in a mock chroot with network access before the SRPM is
built, for example to vendor dependencies. It gets `REQPM_OUTPUT`,
`REQPM_RESOURCES` (a copy of the repository), `REQPM_VERSION` and
`REQPM_PARAM_<NAME>`. Files written to `$REQPM_OUTPUT` become extra RPM sources,
except `reqpm-macros` (`name value` lines, each updating `%global name` in the
spec) and `reqpm-info` (`Label: value` lines shown in the build history).

Specs may contain `# ReqPM:project-requires-begin` / `-end` and
`# ReqPM:project-buildrequires-begin` / `-end` blocks. Before every build they are
filled with a `python3dist()` requirement for each package of the dependency
project that is built or provided by the distribution; the rest of the spec,
including fixes, is kept.

[MrMEEE/TAAP](https://github.com/MrMEEE/TAAP) is a complete AWX-based example.

### Testing a release

Testing is available when the template of the latest completed build has a `test`
section for its EL version; otherwise the **Test** button is hidden. The section is
saved with each build, so rebuild after changing it. All settings are optional:

```yaml
    test:
      rhel_version: '10'          # default 10
      script: reqpm/test.sh       # without it only installation is checked
      web:                        # for applications with an HTTPS interface
        port: 8443
        health_path: /ping
        username: admin
      vm:                         # libvirt tests
        cpus: 2
        memory_gb: 4
        disk_gb: 30
        image_url: https://...    # cloud-init qcow2 image, with its image_sha256
        image_sha256: ...
      container:                  # OpenShift tests
        image: ...                # systemd init image with repositories configured
        memory_gb: 8
```

**Test** starts a fresh VM (or a pod on OpenShift), installs the release RPMs,
runs `dnf check`, then the test script as root (with `REQPM_CONTAINER_TEST=1` in
a container) and, with `web`, checks the HTTPS health path. The test password is
in `/root/reqpm-admin-password`. OpenShift tests also provide it in
`REQPM_ADMIN_PASSWORD` from a per-test Secret; a private copy remains on the
shared work volume for the UI and log redaction. The test worker's service
account needs permission to get, create and delete Secrets in the test namespace.
Images left out are ReqPM's EL10 defaults; another `rhel_version` must name both
images. Progress and failures remain in the release's test log.

For web applications, the dropdown beside **Stop Test** provides the link and
lets you show or copy the temporary admin password when the instance is ready.
VM tests use the deliberately weak password `admin`, so they are only suitable for
disposable test instances on trusted networks; OpenShift tests generate a random
one. The HTTPS certificate is self-signed. VM tests are reached through the ReqPM
host, on port 18043 by default.

**Stop Test** cancels startup or removes the running or failed test machine with
its network, tunnel, disk and credentials, including the OpenShift Secret. Logs
are retained. Only one test may be active across all releases. Building or
deleting its release is blocked until cleanup succeeds.

For VM tests, the default Celery tasks worker needs access to system libvirt,
`virsh`, `virt-install`, `qemu-img`, `genisoimage`, OpenSSH, `curl` and a working
systemd user manager. Downloaded images are SHA256-verified and reused.
`RELEASE_TEST_VM_DIR` (worker-owned, not group/world-writable),
`RELEASE_TEST_LIBVIRT_URI`, `RELEASE_TEST_IMAGE_URL` and
`RELEASE_TEST_IMAGE_SHA256` configure the instance defaults. Set
`RELEASE_TEST_WEB_HOST` to the host's LAN hostname/IP if users access ReqPM
through localhost or a reverse proxy; `RELEASE_TEST_WEB_BIND` and
`RELEASE_TEST_WEB_PORT` control tunnel exposure.

## Project Structure

```
ReqPM/
├── backend/
│   ├── reqpm/              # Main Django project
│   ├── apps/
│   │   ├── users/          # User management
│   │   ├── projects/       # Project management
│   │   ├── packages/       # Package management
│   │   ├── builds/         # Build management
│   │   └── repositories/   # Repository management
│   ├── plugins/            # Plugin system
│   │   ├── builders/       # Build system plugins (Mock, etc.)
│   │   └── repositories/   # Repository plugins (createrepo_c, etc.)
│   └── core/               # Core utilities
├── frontend/               # React frontend (TBD)
├── docs/                   # Documentation
└── docker/                 # Docker configurations
```

## API Documentation

API documentation will be available at `/api/docs/` when running the server.

## Development

### Running Tests

```bash
python manage.py test
```

### Code Style

Use application modals (such as `ConfirmDialog`) for confirmations and input
dialogs, never browser-native `alert`, `confirm` or `prompt` popups. Frontend
ESLint rules enforce this for both bare and window/global calls.

```bash
# Format code
black .

# Lint code
flake8 .
pylint backend/
```

## Production Deployment

See [docs/deployment.md](docs/deployment.md) for production deployment instructions.

## Contributing

Contributions are welcome! Please read our contributing guidelines (TBD).

## License

[To be determined]

## Inspired By

- [awx-rpm-v2](https://github.com/MrMEEE/awx-rpm-v2)
- [OpenSUSE Build Service](https://github.com/openSUSE/open-build-service)
- [Mock](https://github.com/rpm-software-management/mock)
