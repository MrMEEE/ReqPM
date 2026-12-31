#!/usr/bin/env python3
"""ReqPM application release manager."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = PROJECT_ROOT / "frontend" / "version.json"
README_FILE = PROJECT_ROOT / "README.md"


class ReleaseError(RuntimeError):
    pass


class ReleaseManager:
    def __init__(self, dry_run: bool = False) -> None:
        self.dry_run = dry_run
        self._changes: list[str] = []

    def info(self, message: str) -> None:
        prefix = "[DRY-RUN] " if self.dry_run else ""
        print(f"{datetime.now():%H:%M:%S}  {prefix}{message}")

    def _run(self, command: list[str], *, read_only: bool = False,
             check: bool = True) -> subprocess.CompletedProcess:
        self.info(f"$ {' '.join(command)}")
        if self.dry_run and not read_only:
            return subprocess.CompletedProcess(command, 0, "", "")
        return subprocess.run(
            command, cwd=PROJECT_ROOT, capture_output=True, text=True, check=check,
        )

    @staticmethod
    def parse_version(value: str) -> tuple[int, int, int]:
        match = re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", value.strip())
        if not match:
            raise ReleaseError(f"Invalid version format: {value!r} (expected X.Y.Z)")
        return int(match.group(1)), int(match.group(2)), int(match.group(3))

    @staticmethod
    def fmt(parts: tuple[int, int, int]) -> str:
        return ".".join(str(part) for part in parts)

    def current_version(self) -> str:
        version = json.loads(VERSION_FILE.read_text(encoding="utf-8"))["version"]
        self.parse_version(version)
        return version

    def bump(self, current: str, mode: str) -> str:
        major, minor, patch = self.parse_version(current)
        if mode == "major":
            return self.fmt((major + 1, 0, 0))
        if mode == "minor":
            return self.fmt((major, minor + 1, 0))
        return self.fmt((major, minor, patch + 1))

    def check_git_state(self) -> None:
        branch = self._run(["git", "branch", "--show-current"], read_only=True).stdout.strip()
        if branch not in ("main", "master"):
            raise ReleaseError(f"Releases must be made from main/master (current: {branch or 'detached HEAD'})")
        status = self._run(["git", "status", "--porcelain"], read_only=True).stdout.strip()
        if status:
            raise ReleaseError(f"Working tree has uncommitted changes:\n{status}")

    def check_tag_doesnt_exist(self, version: str) -> None:
        tag = f"v{version}"
        if self._run(["git", "tag", "-l", tag], read_only=True).stdout.strip():
            raise ReleaseError(f"Tag {tag} already exists")
        remote = self._run(
            ["git", "ls-remote", "--exit-code", "origin", f"refs/tags/{tag}"],
            read_only=True, check=False,
        )
        if remote.returncode == 0:
            raise ReleaseError(f"Tag {tag} already exists on origin")
        if remote.returncode != 2:
            raise ReleaseError(f"Cannot check tags on origin: {remote.stderr.strip()}")

    def update_release_files(self, new_version: str) -> None:
        data = json.loads(VERSION_FILE.read_text(encoding="utf-8"))
        data["version"] = new_version
        data["build_date"] = datetime.now().strftime("%Y-%m-%d")
        text = README_FILE.read_text(encoding="utf-8")
        if "**Current version:**" in text:
            text, count = re.subn(
                r"(?m)^(\*\*Current version:\*\*\s*)\S+",
                rf"\g<1>{new_version}", text, count=1,
            )
        else:
            text, count = re.subn(
                r"(?m)^(# ReqPM[^\n]*\n)",
                rf"\g<1>\n**Current version:** {new_version}\n", text, count=1,
            )
        if not count:
            raise ReleaseError("Could not find the ReqPM heading or current version in README.md")
        if not self.dry_run:
            VERSION_FILE.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            README_FILE.write_text(text, encoding="utf-8")
        self._changes.append(str(VERSION_FILE.relative_to(PROJECT_ROOT)))
        self._changes.append(str(README_FILE.relative_to(PROJECT_ROOT)))

    def git_commit_tag_push(self, new_version: str) -> None:
        tag = f"v{new_version}"
        self._run(["git", "add", *self._changes])
        self._run([
            "git", "commit", "-m", f"chore: release {new_version}", "-m",
            "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>",
        ])
        self._run(["git", "tag", "-a", tag, "-m", f"Release {new_version}"])
        self._run(["git", "push", "--atomic", "origin", "HEAD", tag])
        self.info(f"Release {tag} committed, tagged and pushed")

    def run(self, mode: str, explicit_version: str | None) -> None:
        current = self.current_version()
        new_version = (
            self.fmt(self.parse_version(explicit_version))
            if explicit_version is not None else self.bump(current, mode)
        )
        if new_version == current:
            raise ReleaseError(f"Version {new_version} is already current")
        self.info(f"Current version : {current}")
        self.info(f"New version     : {new_version}")
        self.check_git_state()
        self.check_tag_doesnt_exist(new_version)
        self.update_release_files(new_version)
        self.git_commit_tag_push(new_version)


def main() -> None:
    parser = argparse.ArgumentParser(description="ReqPM application release manager")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--major", action="store_true", help="Bump the major version")
    group.add_argument("--minor", action="store_true", help="Bump the minor version")
    group.add_argument("--patch", action="store_true", help="Bump the patch version (default)")
    group.add_argument("--version", metavar="X.Y.Z", help="Set an explicit version")
    parser.add_argument("--dry-run", action="store_true", help="Preview without changing files or Git")
    args = parser.parse_args()
    mode = "major" if args.major else "minor" if args.minor else "patch"
    try:
        ReleaseManager(dry_run=args.dry_run).run(mode, args.version)
    except subprocess.CalledProcessError as exc:
        print(f"ERROR: {' '.join(exc.cmd)}\n{exc.stderr or exc.stdout}", file=sys.stderr)
        raise SystemExit(1) from exc
    except (ReleaseError, OSError, ValueError, KeyError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
