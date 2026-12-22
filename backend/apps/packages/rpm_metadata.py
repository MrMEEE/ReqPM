"""Read metadata from built binary RPMs."""

import subprocess
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def collect_rpm_metadata(rpm_paths):
    """Return file, runtime requirement and provide lists for each binary RPM."""
    metadata = []
    for path in sorted(set(rpm_paths)):
        if path.endswith(('.src.rpm', '.nosrc.rpm')):
            continue
        fields = {}
        for field, option in (('name', '--queryformat'), ('files', '--list'),
                              ('requires', '--requires'), ('provides', '--provides')):
            command = ['rpm', '-qp', option]
            if field == 'name':
                command.append('%{NAME}-%{VERSION}-%{RELEASE}.%{ARCH}')
            command.append(str(path))
            result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=120)
            fields[field] = result.stdout.strip() if field == 'name' else result.stdout.splitlines()
        metadata.append({'filename': Path(path).name, **fields})
    return metadata


def update_rpm_metadata(package, rpm_paths):
    """Set metadata or record an explicit inspection error on the package."""
    try:
        package.rpm_metadata = collect_rpm_metadata(rpm_paths or [])
        package.rpm_metadata_error = (
            '' if package.rpm_metadata else 'Build produced no binary RPMs to inspect.'
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.exception("Could not inspect built RPMs for %s", package.name)
        package.rpm_metadata = []
        detail = getattr(exc, 'stderr', '') or str(exc)
        package.rpm_metadata_error = f'Could not inspect built RPM metadata: {detail}'
