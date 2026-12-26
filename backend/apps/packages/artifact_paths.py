"""Locations for disposable build work and retained RPM results."""

import os
import shutil
import tempfile
from pathlib import Path

from django.conf import settings


def project_repository_root(project_id):
    root = settings.REQPM.get('PROJECT_REPOSITORY_DIR')
    return (Path(root) if root else Path(settings.REQPM['BUILD_DIR']) / 'projects') / str(project_id)


def release_repository_root(release_id):
    root = settings.REQPM.get('RELEASE_REPOSITORY_DIR')
    if root:
        return Path(root) / str(release_id) / 'repo'
    return Path(settings.REQPM['BUILD_DIR']) / 'releases' / str(release_id) / 'repo'


def retain_rpm_results(srpm_path, rpm_paths):
    """Copy successful RPM outputs out of scratch storage when configured."""
    retained = settings.REQPM.get('RETAINED_ARTIFACTS_DIR')
    if not retained:
        return srpm_path, rpm_paths

    scratch = Path(settings.REQPM['BUILD_DIR']).resolve()
    destination = Path(retained).resolve()

    def retain(path):
        source = Path(path).resolve(strict=True)
        relative = source.relative_to(scratch)
        if not source.is_file() or source.suffix != '.rpm':
            raise ValueError(f'Not an RPM build result: {source}')
        target = destination / relative
        if target == source:
            return str(source)
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix='.reqpm-', dir=target.parent)
        try:
            with os.fdopen(fd, 'wb') as output, source.open('rb') as input_file:
                shutil.copyfileobj(input_file, output)
            os.chmod(temporary, 0o664)
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return str(target)

    return retain(srpm_path) if srpm_path else srpm_path, [retain(path) for path in rpm_paths]
