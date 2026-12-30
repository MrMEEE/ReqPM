"""Refresh project-local RPM repository metadata."""

import subprocess
from pathlib import Path


def refresh_project_repository(repo_dir: Path) -> None:
    try:
        subprocess.run(
            ["createrepo_c", "--update", str(repo_dir)],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        raise subprocess.SubprocessError(f"createrepo_c failed for {repo_dir}: {detail}") from exc
