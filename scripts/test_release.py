import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import date
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "work"
        self.root.mkdir()
        self.remote = Path(temporary.name) / "origin.git"
        subprocess.run(["git", "init", "--bare", str(self.remote)], capture_output=True, check=True)
        self.git("init", "--initial-branch=main")
        for key, value in (
            ("user.name", "Release Test"),
            ("user.email", "release@example.test"),
            ("commit.gpgsign", "false"),
            ("tag.gpgsign", "false"),
            ("core.hooksPath", ".git/hooks"),
        ):
            self.git("config", key, value)
        (self.root / "scripts").mkdir()
        (self.root / "frontend").mkdir()
        shutil.copy2(PROJECT_ROOT / "release.sh", self.root / "release.sh")
        shutil.copy2(PROJECT_ROOT / "scripts/release.py", self.root / "scripts/release.py")
        self.version_file = self.root / "frontend/version.json"
        self.version_file.write_text(
            '{"version": "0.1.0", "build_date": "2000-01-01"}\n', encoding="utf-8",
        )
        self.readme = self.root / "README.md"
        self.readme.write_text("# ReqPM\n\nExample application.\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", "Initial")
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-u", "origin", "main")

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.root, capture_output=True, text=True, check=True,
        ).stdout.strip()

    def release(self, *args):
        return subprocess.run(
            [str(self.root / "release.sh"), *args],
            cwd=self.root.parent, capture_output=True, text=True,
        )

    def test_release_bumps_metadata_commits_tags_and_pushes(self):
        for flags, version in (
            ((), "0.1.1"),
            (("--minor",), "0.2.0"),
            (("--major",), "1.0.0"),
            (("--version", "2.4.6"), "2.4.6"),
        ):
            with self.subTest(flags=flags):
                result = self.release(*flags)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(self.version_file.read_text()), {
                    "version": version, "build_date": date.today().isoformat(),
                })
                self.assertIn(f"**Current version:** {version}\n", self.readme.read_text())
                self.assertEqual(self.readme.read_text().count("**Current version:**"), 1)
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.assertEqual(self.git("cat-file", "-t", f"v{version}"), "tag")
                head = self.git("rev-parse", "HEAD")
                self.assertEqual(self.git("rev-parse", f"v{version}^{{}}"), head)
                self.assertIn(head, self.git("ls-remote", "origin", "refs/heads/main"))
                self.assertIn(head, self.git("ls-remote", "origin", f"refs/tags/v{version}^{{}}"))

    def test_dry_run_does_not_change_files_commits_tags_or_remote(self):
        before = (self.version_file.read_bytes(), self.readme.read_bytes())
        head = self.git("rev-parse", "HEAD")
        remote = self.git("ls-remote", "origin")
        result = self.release("--minor", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[DRY-RUN]", result.stdout)
        self.assertIn("0.2.0", result.stdout)
        self.assertEqual((self.version_file.read_bytes(), self.readme.read_bytes()), before)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("tag", "--list"), "")
        self.assertEqual(self.git("ls-remote", "origin"), remote)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_invalid_or_unchanged_version_is_rejected_without_writes(self):
        before = self.version_file.read_bytes()
        head = self.git("rev-parse", "HEAD")
        for version in ("v1.2.3", "1.2", "01.2.3", "1.2.3-rc1", "0.1.0"):
            with self.subTest(version=version):
                result = self.release("--version", version)
                self.assertEqual(result.returncode, 1)
                self.assertIn("ERROR:", result.stderr)
                self.assertEqual(self.version_file.read_bytes(), before)
                self.assertEqual(self.git("rev-parse", "HEAD"), head)
                self.assertEqual(self.git("status", "--porcelain"), "")

    def test_dirty_tree_and_nonrelease_branch_are_rejected(self):
        self.readme.write_text(self.readme.read_text() + "Uncommitted edits\n")
        result = self.release()
        self.assertEqual(result.returncode, 1)
        self.assertIn("uncommitted changes", result.stderr)
        self.git("add", "README.md")
        self.git("commit", "-m", "Update example")
        self.git("switch", "-c", "feature")
        result = self.release()
        self.assertEqual(result.returncode, 1)
        self.assertIn("main/master", result.stderr)
        self.assertEqual(json.loads(self.version_file.read_text())["version"], "0.1.0")

    def test_existing_local_and_remote_tags_are_rejected(self):
        self.git("tag", "v0.1.1")
        result = self.release()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Tag v0.1.1 already exists", result.stderr)
        self.git("tag", "v0.2.0")
        self.git("push", "origin", "v0.2.0")
        self.git("tag", "-d", "v0.2.0")
        result = self.release("--minor")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Tag v0.2.0 already exists on origin", result.stderr)
        self.assertEqual(json.loads(self.version_file.read_text())["version"], "0.1.0")
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_invalid_readme_is_rejected_before_updating_version(self):
        self.readme.write_text("Missing application heading\n", encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-m", "Invalid example heading")
        result = self.release()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Could not find the ReqPM heading", result.stderr)
        self.assertEqual(json.loads(self.version_file.read_text())["version"], "0.1.0")
        self.assertEqual(self.git("status", "--porcelain"), "")
