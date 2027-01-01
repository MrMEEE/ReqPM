"""
Mock builder plugin - Uses Mock for building RPMs

Key design for concurrent builds:
1. Build SRPMs with rpmbuild (not Mock) - fast, no chroot needed
2. Use Mock only for RPM builds from SRPM
3. Use --no-clean to reuse bootstrap chroot (shared, one per target)
4. Use --uniqueext for build chroot (one per package build) to prevent lock conflicts
5. Bootstrap chroot: /var/lib/mock/rhel-10-x86_64/ (shared)
6. Build chroot: /var/lib/mock/rhel-10-x86_64-build{N}/ (unique per build)

This allows multiple concurrent builds of the same target without conflicts.
Based on patterns from https://github.com/MrMEEE/awx-rpm-v2
"""
import os
import fcntl
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Dict, List, Optional
from .base import BaseBuilder, BuildResult
from backend.core.gpg_key_manager import get_gpg_key_manager
from backend.core.log_merger import merge_log_file_paths
from backend.core.source_archives import is_source_archive, parse_pypi_source, valid_source_archive
from backend.plugins.builders.repositories import (
    external_repository_config, parse_external_repositories, write_mock_wrapper,
)
import logging

logger = logging.getLogger(__name__)


def mock_target(rhel_version, enable_epel=False):
    distro = os.getenv('MOCK_TARGET_DISTRO', 'rhel')
    if distro not in ('rhel', 'centos-stream'):
        raise ValueError(f'Unsupported MOCK_TARGET_DISTRO: {distro}')
    return f"{distro}{'+epel' if enable_epel else ''}-{rhel_version}-x86_64"


def _copy_tree(source: str, target: str) -> None:
    """Copy a tree; the copies get this process's ownership and umask."""
    os.mkdir(target)
    for entry in os.scandir(source):
        path = os.path.join(target, entry.name)
        if entry.is_symlink():
            os.symlink(os.readlink(entry.path), path)
        elif entry.is_dir():
            _copy_tree(entry.path, path)
        else:
            shutil.copyfile(entry.path, path)


class MockBuilder(BaseBuilder):
    """
    Mock-based RPM builder
    
    Uses the Mock build system to create RPMs in clean chroot environments
    """
    executor = 'local'
    build_timeout = 14400
    
    def __init__(self, config: Dict):
        super().__init__(config)
        self.mock_bin = self._find_mock_binary()
        reqpm_config = getattr(config, 'REQPM', {})
        self.mock_config_dir = reqpm_config.get('MOCK_CONFIG_DIR', '/etc/mock')
        self.cache_dir = reqpm_config.get('MOCK_CACHE_DIR', '/var/cache/mock')
        self.gpg_keys_cache_dir = reqpm_config.get('GPG_KEYS_CACHE_DIR', '/var/cache/reqpm/distribution-gpg-keys')
        self.auto_update_gpg_keys = reqpm_config.get('AUTO_UPDATE_GPG_KEYS', True)
        self.shared_workspace = reqpm_config.get('SHARED_WORKSPACE', False)
        self._gpg_keys_checked = False  # Track if we've checked keys in this session
        # Per-build memory cap (physical RAM + swap) enforced via systemd-run cgroup.
        # DB setting (SystemSettings.mock_memory_limit) takes priority; falls back to
        # the MOCK_MEMORY_LIMIT env-var / settings.py value, then None (no limit).
        env_limit = reqpm_config.get('MOCK_MEMORY_LIMIT', None)
        try:
            from backend.apps.core.models import SystemSettings
            db_limit = SystemSettings.load().mock_memory_limit or None
        except Exception:
            db_limit = None
        self.memory_limit = db_limit or env_limit or None
        # 'kubernetes' runs each RPM build in its own pod, where the limit is
        # the pod's memory limit rather than a systemd-run scope.
        self.executor = reqpm_config.get('BUILD_EXECUTOR', 'local')
        self.build_timeout = reqpm_config.get('BUILD_TIMEOUT_SECONDS') or 14400
        self.pod_memory_request = reqpm_config.get('BUILD_POD_MEMORY_REQUEST', '1Gi')
        self.pod_memory_limit = None
        self.pod_cpu_limit = reqpm_config.get('BUILD_POD_CPU_LIMIT') or '1'
        self.pod_disk_limit = reqpm_config.get('BUILD_POD_DISK_LIMIT') or '20Gi'
        if self.executor == 'kubernetes':
            self.pod_memory_limit = self.memory_limit or reqpm_config.get('BUILD_POD_MEMORY_LIMIT', '8Gi')
            self.memory_limit = None
    
    @property
    def name(self) -> str:
        return "Mock"
    
    @property
    def version(self) -> str:
        """Get Mock version"""
        try:
            result = subprocess.run(
                [self.mock_bin, '--version'],
                capture_output=True,
                text=True,
                timeout=10
            )
            if result.returncode == 0:
                return result.stdout.strip()
        except Exception:
            pass
        return "unknown"
    
    def _find_mock_binary(self) -> str:
        """Find mock binary path"""
        for path in ['/usr/bin/mock', '/usr/local/bin/mock']:
            if os.path.exists(path) and os.access(path, os.X_OK):
                return path
        return 'mock'
    
    def is_available(self) -> bool:
        """Check if Mock is installed and accessible"""
        try:
            result = subprocess.run(
                [self.mock_bin, '--version'],
                capture_output=True,
                timeout=10
            )
            if result.returncode == 0:
                return True
            else:
                logger.error(f"Mock installed but not accessible. Check permissions and group membership.")
                return False
        except FileNotFoundError:
            logger.error(
                "Mock is not installed on this system. "
                "Install it with: sudo dnf install mock\n"
                "See docs/MOCK_SETUP.md for complete setup instructions."
            )
            return False
        except Exception as e:
            logger.error(f"Mock not available: {e}")
            return False
    
    def _ensure_gpg_keys_updated(self) -> bool:
        """
        Ensure GPG keys are up to date before building
        
        This prevents build failures due to outdated or missing GPG keys.
        Updates are performed automatically if enabled and keys are stale.
        
        Returns:
            True if keys are ready, False if update failed
        """
        # Only check once per builder instance to avoid redundant updates
        if self._gpg_keys_checked:
            return True
        
        if not self.auto_update_gpg_keys:
            logger.debug("Automatic GPG key updates are disabled")
            self._gpg_keys_checked = True
            return True
        
        try:
            logger.info("Checking GPG keys status...")
            manager = get_gpg_key_manager(cache_dir=self.gpg_keys_cache_dir)
            
            # Check if update is needed (max age: 7 days)
            if manager.is_update_needed(max_age_days=7):
                logger.info("GPG keys are stale or missing, updating...")
                success, message = manager.update_keys(force=False)
                
                if success:
                    logger.info(f"GPG keys updated successfully: {message}")
                else:
                    logger.warning(f"Failed to update GPG keys: {message}")
                    # Don't fail the build, just warn
                    # Existing keys might still work
            else:
                logger.debug("GPG keys are up to date")
            
            # Mark as checked
            self._gpg_keys_checked = True
            return True
            
        except Exception as e:
            logger.warning(f"Error checking GPG keys: {e}")
            # Don't fail the build
            self._gpg_keys_checked = True
            return True
    
    def get_available_targets(self) -> List[str]:
        """Get list of available Mock configurations"""
        configs = []
        try:
            config_dir = Path(self.mock_config_dir)
            if config_dir.exists():
                for cfg_file in config_dir.glob('*.cfg'):
                    # Extract config name (without .cfg extension)
                    config_name = cfg_file.stem
                    configs.append(config_name)
        except Exception as e:
            logger.error(f"Error listing Mock configs: {e}")
        
        return sorted(configs)
    
    def validate_target(self, target: str, arch: str = 'x86_64') -> bool:
        """Validate if Mock configuration exists"""
        # Mock config format: usually <dist>-<version>-<arch>.cfg
        # e.g., rhel-9-x86_64.cfg
        config_file = Path(self.mock_config_dir) / f"{target}.cfg"
        return config_file.exists()
    
    def _run_mock_command(
        self,
        args: List[str],
        timeout: int = 3600,
        memory_limit: Optional[str] = None,
    ) -> tuple[int, str, str]:
        """
        Run a mock command with proper privileges

        Args:
            args: Command arguments
            timeout: Command timeout in seconds
            memory_limit: cgroup MemoryMax value (e.g. '8G').  When set the
                command is wrapped in ``systemd-run --scope`` so the kernel
                enforces the limit on physical RAM + swap.  Ignored if
                systemd-run is not found on PATH.

        Returns:
            Tuple of (returncode, stdout, stderr)
        """
        # Build the base mock invocation (with sudo when not running as root).
        if os.geteuid() != 0:
            mock_cmd = ['sudo', '-n', self.mock_bin] + args
        else:
            mock_cmd = [self.mock_bin] + args

        # Optionally wrap with systemd-run to enforce a cgroup memory limit.
        # systemd-run --scope creates a transient systemd scope unit; the
        # kernel OOM-kills the build process if it exceeds MemoryMax.
        #
        # IMPORTANT: systemd-run must run as the *current user* (not via sudo)
        # because the sudoers rule only permits `sudo mock`, not `sudo systemd-run`.
        # The correct structure is therefore:
        #   systemd-run --scope ... -- sudo -n mock ...
        # so the scope is owned by the current user while mock itself still runs
        # as root through the existing sudoers permission.
        cmd = mock_cmd
        if memory_limit:
            import shutil
            if shutil.which('systemd-run'):
                # Use a transient user service so no polkit prompt is needed.
                # --wait blocks until mock exits, preventing partial-log reads
                # and premature fixer execution against an in-progress build.
                scope_cmd = [
                    'systemd-run', '--user', '--wait', '--collect',
                    '-p', f'MemoryMax={memory_limit}',
                    '-p', 'MemorySwapMax=0',
                    '--',
                ]
                cmd = scope_cmd + mock_cmd
                logger.info(f"Memory limit active: MemoryMax={memory_limit} (via systemd-run --user service)")
            else:
                logger.warning(
                    "MOCK_MEMORY_LIMIT is set but systemd-run was not found; "
                    "building without a memory limit"
                )
            
        logger.debug(f"Running mock command: {' '.join(cmd)}")
        
        try:
            # Use English locale to ensure consistent error messages
            env = os.environ.copy()
            env['LANG'] = 'en_US.UTF-8'
            env['LC_ALL'] = 'en_US.UTF-8'
            
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env
            )
            return result.returncode, result.stdout, result.stderr
        except subprocess.TimeoutExpired:
            logger.error(f"Mock command timed out after {timeout}s")
            return -1, "", "Command timed out"
        except Exception as e:
            logger.error(f"Error running mock command: {e}")
            return -1, "", str(e)

    def _detect_required_rustc_version(self, log_text: str) -> Optional[str]:
        """
        Detect rustc minimum version requirement from cargo/maturin failures.

        Typical pattern:
          error: rustc 1.92.0 is not supported ...
            <crate>@<ver> requires rustc 1.94.0
        """
        text = log_text or ""
        if "is not supported by the following packages" not in text or "requires rustc" not in text:
            return None

        versions = re.findall(r"requires\s+rustc\s+([0-9]+(?:\.[0-9]+){1,2})", text)
        if not versions:
            return None

        def _vtuple(v: str):
            parts = [int(x) for x in v.split('.')]
            while len(parts) < 3:
                parts.append(0)
            return tuple(parts[:3])

        return sorted(versions, key=_vtuple)[-1]

    def _provision_newer_rust_toolchain(
        self,
        target: str,
        arch: str,
        unique_ext: str,
        required_version: str,
    ) -> bool:
        """
        Provision a newer Rust/Cargo toolchain inside the existing mock chroot.

        Strategy:
        1. Install rustup
        2. Install and select required toolchain version
        3. Point /usr/bin/{cargo,rustc} to rustup proxies for this chroot
        """
        logger.info(
            f"Attempting rust toolchain upgrade in chroot {target}-{unique_ext} "
            f"to rustc {required_version}"
        )

        # Install a chroot-global rustup toolchain under /opt so the build user
        # can execute it (unlike /root/.cargo which can be permission-restricted).
        chroot_cmds = [
            "dnf -y install curl ca-certificates",
            (
                "mkdir -p /opt/reqpm-rustup /opt/reqpm-cargo && "
                "export RUSTUP_HOME=/opt/reqpm-rustup CARGO_HOME=/opt/reqpm-cargo && "
                "(dnf -y install rustup || true) && "
                "if [ -x /usr/bin/rustup ]; then "
                "  true; "
                "else "
                "  curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain none; "
                "fi"
            ),
            (
                "export RUSTUP_HOME=/opt/reqpm-rustup CARGO_HOME=/opt/reqpm-cargo && "
                "if [ -x /usr/bin/rustup ]; then "
                f"  /usr/bin/rustup toolchain install {required_version} --profile minimal && "
                f"  /usr/bin/rustup default {required_version}; "
                "else "
                f"  /opt/reqpm-cargo/bin/rustup toolchain install {required_version} --profile minimal && "
                f"  /opt/reqpm-cargo/bin/rustup default {required_version}; "
                "fi"
            ),
            "chmod -R a+rX /opt/reqpm-rustup /opt/reqpm-cargo",
            "ln -sf /opt/reqpm-cargo/bin/cargo /usr/bin/cargo",
            "ln -sf /opt/reqpm-cargo/bin/rustc /usr/bin/rustc",
            "cargo --version && rustc --version",
        ]

        for cmd in chroot_cmds:
            args = [
                '-r', target,
                '--arch', arch,
                '--uniqueext', unique_ext,
                '--enable-network',
                '--no-clean',
                '--chroot', f"bash -lc '{cmd}'",
            ]
            rc, out, err = self._run_mock_command(args, timeout=1800, memory_limit=self.memory_limit)
            if rc != 0:
                logger.warning(
                    "Failed to provision newer rust toolchain "
                    f"(cmd={cmd}, rc={rc}): {(err or out or '').strip()[:500]}"
                )
                return False

        logger.info(f"Provisioned rust toolchain {required_version} successfully")
        return True
    
    def fetch_sources(
        self,
        spec_file: str,
        sources_dir: str,
        **kwargs
    ) -> BuildResult:
        """
        Fetch source files from URLs defined in spec file
        
        Parses the spec file for Source/Patch directives and downloads them.
        Based on awx-rpm-v2 getsources script but using Python instead of spectool.
        
        Args:
            spec_file: Path to the spec file
            sources_dir: Directory where sources should be downloaded
        
        Returns:
            BuildResult with success status and log output
        """
        import re
        import requests
        from urllib.parse import urlparse
        
        start_time = time.time()
        log_lines = []
        
        # Ensure sources directory exists
        Path(sources_dir).mkdir(parents=True, exist_ok=True)
        
        logger.info(f"Parsing spec file for sources: {spec_file}")
        log_lines.append(f"Parsing spec file: {spec_file}")
        
        try:
            # Read spec file and extract Source/Patch URLs
            with open(spec_file, 'r') as f:
                spec_content = f.read()
            
            # Extract package name and version from spec
            name_match = re.search(r'^Name:\s+(.+)$', spec_content, re.MULTILINE)
            version_match = re.search(r'^Version:\s+(.+)$', spec_content, re.MULTILINE)
            
            package_name = name_match.group(1).strip() if name_match else None
            package_version = version_match.group(1).strip() if version_match else None
            
            # Remove python3- prefix for PyPI lookups
            pypi_name = package_name.replace('python3-', '').replace('python-', '') if package_name else None
            
            log_lines.append(f"Package: {package_name}, Version: {package_version}, PyPI name: {pypi_name}")
            
            # Find all Source and Patch directives
            # Format: Source0: https://example.com/file.tar.gz
            # or: Source0: %{pypi_source package}
            # or: Patch0: some-patch.patch
            source_pattern = re.compile(r'^(Source|Patch)(\d+):\s+(.+)$', re.MULTILINE | re.IGNORECASE)
            sources = source_pattern.findall(spec_content)
            
            if not sources:
                log_lines.append("No Source/Patch directives found in spec file")
                logger.info("No sources to download")
                return BuildResult(
                    success=True,
                    log_output="\n".join(log_lines),
                    build_duration=int(time.time() - start_time)
                )
            
            log_lines.append(f"Found {len(sources)} source/patch directive(s)")
            
            # Download each source
            downloaded = 0
            for source_type, source_num, source_url in sources:
                source_url = source_url.strip()
                original_url = source_url
                
                # Expand %{pypi_source} macro
                # Format: %{pypi_source package} or %{pypi_source package version}
                if '%{pypi_source' in source_url and pypi_name and package_version:
                    macro_package, macro_version, extension, explicit_extension = parse_pypi_source(
                        source_url, pypi_name, package_version,
                    )
                    
                    # Use PyPI JSON API to get the real download URL
                    source_url = self._resolve_pypi_source_url(
                        macro_package, macro_version, log_lines,
                        **({'extension': extension} if explicit_extension else {}),
                    )
                    
                    if not source_url:
                        # Fallback: try the conventional URL pattern
                        first_letter = macro_package[0].lower()
                        source_url = f"https://pypi.io/packages/source/{first_letter}/{macro_package}/{macro_package}-{macro_version}.{extension}"
                        log_lines.append(f"PyPI API fallback, trying conventional URL: {source_url}")
                    else:
                        log_lines.append(f"Resolved via PyPI API: {original_url} -> {source_url}")
                
                # Skip if it's a local file (doesn't start with http/https/ftp)
                if not source_url.startswith(('http://', 'https://', 'ftp://')):
                    log_lines.append(f"Skipping {source_type}{source_num}: {source_url} (local file or unexpanded macro)")
                    continue
                
                # Extract filename from URL
                parsed_url = urlparse(source_url)
                filename = Path(parsed_url.path).name
                
                if not filename:
                    log_lines.append(f"Warning: Could not extract filename from {source_url}")
                    continue
                
                output_path = Path(sources_dir) / filename
                
                try:
                    lock_dir = Path(sources_dir) / '.reqpm-downloads'
                    lock_dir.mkdir(exist_ok=True)
                    with (lock_dir / f'{filename}.lock').open('a') as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                        if output_path.exists() and (
                            not is_source_archive(filename) or valid_source_archive(output_path)
                        ):
                            log_lines.append(f"Already exists: {filename}")
                            downloaded += 1
                            continue
                        if output_path.exists():
                            log_lines.append(f"Invalid source archive; downloading again: {filename}")
                            logger.warning("Invalid source archive; downloading again: %s", output_path)

                        log_lines.append(f"Downloading {source_type}{source_num}: {source_url}")
                        logger.info(f"Downloading {source_url} -> {output_path}")
                        temp_path = None
                        try:
                            with closing(requests.get(source_url, timeout=300, stream=True)) as response:
                                response.raise_for_status()
                                with tempfile.NamedTemporaryFile(dir=lock_dir, prefix='download-', suffix='.part', delete=False) as temp:
                                    temp_path = Path(temp.name)
                                    for chunk in response.iter_content(chunk_size=8192):
                                        temp.write(chunk)
                            if is_source_archive(filename) and not valid_source_archive(temp_path, filename):
                                raise ValueError(f"Downloaded source archive is invalid or incomplete: {filename}")
                            file_size = temp_path.stat().st_size
                            if getattr(self, 'shared_workspace', False):
                                temp_path.chmod(0o660)
                            os.replace(temp_path, output_path)
                            log_lines.append(f"Downloaded: {filename} ({file_size} bytes)")
                            downloaded += 1
                        finally:
                            if temp_path is not None:
                                temp_path.unlink(missing_ok=True)

                except (requests.RequestException, OSError, ValueError) as e:
                    error_msg = f"Failed to download {source_url}: {str(e)}"
                    log_lines.append(f"ERROR: {error_msg}")
                    logger.error(error_msg)
                    return BuildResult(
                        success=False,
                        error_message=error_msg,
                        log_output="\n".join(log_lines),
                        build_duration=int(time.time() - start_time)
                    )
            
            log_lines.append(f"Successfully processed {downloaded} source(s)")
            logger.info(f"Source fetching complete: {downloaded} files")
            
            return BuildResult(
                success=True,
                log_output="\n".join(log_lines),
                build_duration=int(time.time() - start_time)
            )
            
        except Exception as e:
            error_msg = f"Source fetch exception: {str(e)}"
            log_lines.append(f"ERROR: {error_msg}")
            logger.error(error_msg)
            return BuildResult(
                success=False,
                error_message=error_msg,
                log_output="\n".join(log_lines),
                build_duration=int(time.time() - start_time)
            )
    
    def _resolve_pypi_source_url(self, package_name: str, version: str, log_lines: list, extension: str = '') -> Optional[str]:
        """
        Query the PyPI JSON API to find the real download URL for a package.
        
        Prefers sdist (.tar.gz, .zip), falls back to wheel (.whl) if no sdist available.
        
        Args:
            package_name: PyPI package name (without python3- prefix)
            version: Package version
            log_lines: List to append log messages to
            
        Returns:
            The download URL string, or None if not found
        """
        import json
        import urllib.request
        import urllib.error
        
        # Try the exact version first, then try without version
        urls_to_try = [
            f"https://pypi.org/pypi/{package_name}/{version}/json",
            f"https://pypi.org/pypi/{package_name}/json",
        ]
        
        for api_url in urls_to_try:
            try:
                log_lines.append(f"Querying PyPI API: {api_url}")
                req = urllib.request.Request(api_url, headers={'Accept': 'application/json'})
                with urllib.request.urlopen(req, timeout=15) as response:
                    data = json.loads(response.read().decode())
                
                # Get URLs for the specific version
                urls = data.get('urls', [])
                
                # The non-versioned endpoint's urls describe the latest release,
                # not necessarily the requested version.
                if 'releases' in data:
                    urls = data['releases'].get(version, [])
                if extension:
                    urls = [entry for entry in urls if entry.get('filename', '').endswith(f'.{extension}')]
                
                if not urls:
                    log_lines.append(f"No download URLs found for {package_name} {version}")
                    continue
                
                # Prefer sdist (source distribution)
                for url_info in urls:
                    if url_info.get('packagetype') == 'sdist':
                        source_url = url_info.get('url')
                        log_lines.append(f"Found sdist: {url_info.get('filename')}")
                        return source_url
                
                # Fallback: any .tar.gz or .zip file
                for url_info in urls:
                    filename = url_info.get('filename', '')
                    if filename.endswith(('.tar.gz', '.tar.bz2', '.zip')):
                        source_url = url_info.get('url')
                        log_lines.append(f"Found archive: {filename}")
                        return source_url
                
                # Last resort: use any available download (wheel)
                if urls:
                    source_url = urls[0].get('url')
                    log_lines.append(f"Using wheel as fallback: {urls[0].get('filename')}")
                    return source_url
                    
            except urllib.error.HTTPError as e:
                log_lines.append(f"PyPI API returned {e.code} for {api_url}")
                continue
            except Exception as e:
                log_lines.append(f"PyPI API error: {str(e)}")
                continue
        
        return None

    def prepare(self, package_id: Optional[int] = None, **args) -> tuple[bool, str]:
        """``run_prepare`` on this host, or in a build pod with the Kubernetes executor."""
        if self.executor == 'kubernetes':
            from .pod import run_prepare_in_pod
            return run_prepare_in_pod(
                args,
                memory_limit=self.pod_memory_limit,
                memory_request=self.pod_memory_request,
                package_id=package_id,
                cpu_limit=self.pod_cpu_limit,
                disk_limit=self.pod_disk_limit,
            )
        return self.run_prepare(**args)

    def run_prepare(
        self,
        script: str,
        target: str,
        packages: List[str],
        environment: Dict[str, str],
        resources_archive: Optional[str],
        output_dir: str,
        timeout: int = 1800,
    ) -> tuple[bool, str]:
        """
        Run a release template's prepare script in a mock chroot with network.

        ``output_dir`` must not exist; it receives the script's output files.
        Returns ``(success, log)``.
        """
        self._ensure_gpg_keys_updated()
        root = ['-r', target, '--uniqueext', f'prepare-{os.getpid()}-{int(time.time())}']
        work = '/builddir/reqpm'
        log = []

        def mock(*args) -> None:
            code, stdout, stderr = self._run_mock_command([*root, *args], timeout=timeout)
            # Mock's own progress is on stderr; the script's output on stdout.
            log.append(stdout if code == 0 else f'{stdout}\n{stderr}')
            if code != 0:
                raise RuntimeError(f'mock {args[0]} failed with code {code}')

        exports = ''.join(f'export {name}={shlex.quote(value)}\n' for name, value in {
            **environment, 'REQPM_OUTPUT': f'{work}/output', 'REQPM_RESOURCES': f'{work}/release-resources',
        }.items())
        with tempfile.TemporaryDirectory(prefix='reqpm-prepare-') as tmp:
            (Path(tmp) / 'prepare.sh').write_text(script)
            (Path(tmp) / 'run.sh').write_text(
                f'set -e\n{exports}cd {work}\n'
                'if [ -f release-resources.tar.gz ]; then tar -xzf release-resources.tar.gz; fi\n'
                # Mock can die with SIGPIPE (losing the log) while relaying long-running output.
                'status=0\nbash prepare.sh > prepare.log 2>&1 || status=$?\ncat prepare.log\nexit $status\n'
            )
            try:
                mock('--init')
                if packages:
                    mock('--install', *packages)
                mock('--chroot', f'mkdir -p {work}/output')
                for name in ('prepare.sh', 'run.sh'):
                    mock('--copyin', str(Path(tmp) / name), f'{work}/{name}')
                if resources_archive:
                    mock('--copyin', resources_archive, f'{work}/release-resources.tar.gz')
                mock('--enable-network', '--chroot', f'bash {work}/run.sh')
                # Mock copies with the mock group instead of this process's, which
                # cannot write to output_dir's parent on a root-squashed volume.
                staged = str(Path(tmp) / 'output')
                mock('--copyout', f'{work}/output', staged)
                _copy_tree(staged, output_dir)
                return True, '\n'.join(log).strip()
            except (RuntimeError, OSError) as exc:
                return False, '\n'.join([*log, str(exc)]).strip()
            finally:
                self._run_mock_command([*root, '--clean'], timeout=600)

    def build_srpm(
        self,
        spec_file: str,
        sources_dir: str,
        output_dir: str,
        target: Optional[str] = None,
        **kwargs
    ) -> BuildResult:
        """
        Build SRPM using rpmbuild directly (not Mock)
        
        AWX-RPM builds SRPMs with rpmbuild -bs, then uses Mock for RPM builds
        """
        start_time = time.time()
        
        # Prepare output directory
        Path(output_dir).mkdir(parents=True, exist_ok=True)
        
        # Build SRPM with rpmbuild (like AWX-RPM does)
        cmd = [
            'rpmbuild',
            '-bs',
            '--define', f'_topdir {output_dir}',
            '--define', f'_sourcedir {sources_dir}',
            '--define', f'_srcrpmdir {output_dir}',
            spec_file
        ]
        
        logger.info(f"Building SRPM: {' '.join(cmd)}")
        
        try:
            # Use English locale to ensure consistent error messages
            env = os.environ.copy()
            env['LANG'] = 'en_US.UTF-8'
            env['LC_ALL'] = 'en_US.UTF-8'
            
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=600,
                env=env
            )
            
            build_duration = int(time.time() - start_time)
            log_output = f"{result.stdout}\n{result.stderr}"
            
            if result.returncode == 0:
                # Find the built SRPM
                srpm_files = list(Path(output_dir).glob('*.src.rpm'))
                if srpm_files:
                    return BuildResult(
                        success=True,
                        srpm_path=str(srpm_files[0]),
                        log_output=log_output,
                        build_duration=build_duration
                    )
                else:
                    return BuildResult(
                        success=False,
                        error_message="SRPM file not found after build",
                        log_output=log_output,
                        build_duration=build_duration
                    )
            else:
                return BuildResult(
                    success=False,
                    error_message=f"rpmbuild failed with code {result.returncode}",
                    log_output=log_output,
                    build_duration=build_duration
                )
        except Exception as e:
            return BuildResult(
                success=False,
                error_message=f"Build exception: {str(e)}",
                log_output="",
                build_duration=int(time.time() - start_time)
            )
    
    def build_rpm(
        self,
        srpm_path: str,
        target: str,
        arch: str,
        output_dir: str,
        **kwargs
    ) -> BuildResult:
        """
        Build RPM using mock --rebuild
        
        Uses --uniqueext to allow concurrent builds without conflicts.
        The uniqueext only affects the build chroot, not the bootstrap chroot.
        Uses --no-clean to reuse the bootstrap chroot (which is shared).
        """
        package_id = kwargs.pop('package_id', None)
        build_target = kwargs.pop('build_target', 'auto')
        if self.executor == 'kubernetes':
            from backend.apps.builds.remote import build_remotely
            from .pod import build_rpm_in_pod
            build_args = {'srpm_path': srpm_path, 'target': target, 'arch': arch,
                          'output_dir': output_dir, **kwargs}
            # A connected builder machine takes precedence over a build pod.
            if build_target != 'reqpm':
                requested_builder_id = int(build_target.split(':', 1)[1]) if build_target.startswith('builder:') else None
                result = build_remotely(
                    build_args, package_id=package_id,
                    memory_limit=self.pod_memory_limit, timeout=self.build_timeout,
                    requested_builder_id=requested_builder_id,
                )
                if result is not None:
                    return result
                if requested_builder_id is not None:
                    return BuildResult(success=False, error_message='The selected remote builder could not run the build.',
                                       resource_failure='builder')
            return build_rpm_in_pod(
                build_args,
                memory_limit=self.pod_memory_limit,
                memory_request=self.pod_memory_request,
                package_id=package_id,
                cpu_limit=self.pod_cpu_limit,
                timeout=self.build_timeout,
                disk_limit=self.pod_disk_limit,
            )

        if build_target.startswith('builder:'):
            return BuildResult(success=False, error_message='Remote builders are not supported by this executor.',
                               resource_failure='builder')
        start_time = time.time()
        
        # Ensure GPG keys are up to date before building
        # This prevents GPG key mismatch errors in RHEL builds
        self._ensure_gpg_keys_updated()
        
        # Prepare output directory
        Path(output_dir).mkdir(parents=True, exist_ok=True)

        # Prevent stale log reuse across repeated builds for the same package.
        # This output directory is shared per package, so remove previous mock
        # log files before starting a new rebuild.
        stale_logs = ['build.log', 'root.log', 'state.log', 'hw_info.log']
        for stale_name in stale_logs:
            stale_path = Path(output_dir) / stale_name
            if stale_path.exists() and stale_path.is_file():
                try:
                    stale_path.unlink()
                    logger.debug(f"Removed stale log before rebuild: {stale_name}")
                except Exception as e:
                    logger.warning(f"Could not remove stale log {stale_name}: {e}")
        
        # Get unique extension for this build
        unique_ext = kwargs.get('unique_ext', f"build{int(time.time())}")
        
        # Mock rebuild command
        # --no-clean: Reuse bootstrap chroot (shared, no uniqueext)
        # --uniqueext: Make build chroot unique (prevents lock conflicts)
        args = [
            '-r', target,
            '--arch', arch,
            '--uniqueext', unique_ext,  # Unique build chroot for concurrent builds
        ]
        # Network stays enabled by default; releases can opt out (enable_network=False).
        if kwargs.get('enable_network', True):
            args.append('--enable-network')
        args += [
            '--resultdir', output_dir,
            '--no-clean',  # Reuse bootstrap chroot
            '--rpmbuild-opts=--nocheck',  # Skip tests
        ]
        repository_config = external_repository_config(
            parse_external_repositories(kwargs.get('external_repositories', ''))
        )

        # Add project-local repo so already-built packages in this project are
        # available as build dependencies without needing to be in a remote repo.
        # Guard against accidental cross-project contamination by ensuring the
        # repo path belongs to the same project id when provided.
        local_repo_dir = kwargs.get('local_repo_dir')
        project_id = kwargs.get('project_id')
        if local_repo_dir and Path(local_repo_dir).exists():
            resolved_repo = Path(local_repo_dir).resolve()
            allow_repo = True

            if project_id is not None:
                try:
                    expected_anchor = Path('projects') / str(int(project_id))
                    allow_repo = expected_anchor in resolved_repo.parents or str(expected_anchor) in str(resolved_repo)
                except Exception:
                    allow_repo = False

            if allow_repo:
                repo_url = f'file://{resolved_repo}'
                if kwargs.get('prefer_local_repo'):
                    # --addrepo cannot set a priority, so wrap the target config and add the
                    # repo with priority=1: dnf then prefers the project's curated versions
                    # over newer distro packages (e.g. for releases installing the whole set).
                    repository_config += (
                        "[reqpm-project-local]\n"
                        "name=ReqPM project local repository\n"
                        f"baseurl={repo_url}\n"
                        "enabled=1\n"
                        "gpgcheck=0\n"
                        "priority=1\n"
                        "module_hotfixes=1\n"
                        "skip_if_unavailable=False\n"
                    )
                    logger.info(f"Adding preferred project local repo: {repo_url}")
                else:
                    args += ['--addrepo', repo_url]
                    logger.info(f"Adding project local repo: {repo_url}")
            else:
                logger.warning(
                    f"Skipping local repo outside project scope: {resolved_repo} (project_id={project_id})"
                )

        # A CPU limit does not change the CPU count compilers see, so tell them
        # how many jobs to start. Some ignore the macro and need a variable.
        environment = {}
        jobs = kwargs.get('jobs')
        if jobs:
            args += ['--define', f'_smp_ncpus_max {jobs}']
            environment = {name: str(jobs) for name in (
                'CARGO_BUILD_JOBS', 'CMAKE_BUILD_PARALLEL_LEVEL',
                'GRPC_PYTHON_BUILD_EXT_COMPILER_JOBS', 'MAX_JOBS', 'NPY_NUM_BUILD_JOBS',
            )}

        if repository_config or environment:
            wrapper = Path(output_dir) / 'reqpm-mock.cfg'
            write_mock_wrapper(wrapper, target, repository_config, environment)
            args[args.index('-r') + 1] = str(wrapper)

        args += ['--rebuild', srpm_path]
        
        logger.info(f"Building RPM with Mock: {target} {arch} (uniqueext={unique_ext})")
        
        build_log_path = Path(output_dir) / "build.log"
        root_log_path = Path(output_dir) / "root.log"
        state_log_path = Path(output_dir) / "state.log"

        def _read_mock_logs(run_started_at: float) -> tuple[str, str, str]:
            logger.info(f"Checking for Mock logs in: {output_dir}")
            logger.info(f"build.log exists: {build_log_path.exists()}")
            logger.info(f"root.log exists: {root_log_path.exists()}")
            logger.info(f"state.log exists: {state_log_path.exists()}")

            def _is_fresh(path: Path) -> bool:
                try:
                    return path.exists() and path.stat().st_mtime >= (run_started_at - 2)
                except Exception:
                    return False

            try:
                output_path = Path(output_dir)
                if output_path.exists():
                    files = list(output_path.iterdir())
                    logger.info(f"Files in output dir: {[f.name for f in files]}")
            except Exception as e:
                logger.warning(f"Could not list output directory: {e}")

            persisted_log_paths = [p for p in [build_log_path] if _is_fresh(p)]
            detailed_log = merge_log_file_paths(persisted_log_paths, sort_by_time=False)

            root_log_content = ""
            if _is_fresh(root_log_path):
                try:
                    size = root_log_path.stat().st_size
                    logger.info(f"Read root.log: {size} bytes")
                    with open(root_log_path, 'r', errors='replace') as f:
                        root_log_content = f.read(1024 * 1024)
                except Exception as e:
                    logger.warning(f"Could not read root.log: {e}")
            elif root_log_path.exists():
                logger.warning("Ignoring stale root.log from previous run")

            state_log_content = ""
            if _is_fresh(state_log_path):
                try:
                    with open(state_log_path, 'r', errors='replace') as f:
                        state_log_content = f.read(256 * 1024)
                except Exception as e:
                    logger.warning(f"Could not read state.log: {e}")
            elif state_log_path.exists():
                logger.warning("Ignoring stale state.log from previous run")

            if _is_fresh(build_log_path):
                try:
                    logger.info(f"Read build.log: {build_log_path.stat().st_size} bytes")
                except Exception as e:
                    logger.warning(f"Could not stat build.log: {e}")
            elif build_log_path.exists():
                logger.warning("Ignoring stale build.log from previous run")

            return detailed_log, root_log_content, state_log_content

        run_started_at = time.time()
        returncode, stdout, stderr = self._run_mock_command(
            args, timeout=self.build_timeout, memory_limit=self.memory_limit
        )
        log_output, root_log_output, state_log_output = _read_mock_logs(run_started_at)

        # Some mock failures (notably early infra/depsolver exits) may return
        # little or no persisted build/root logs. Preserve command stdout/stderr
        # so callers can classify and auto-fix instead of getting opaque code-only failures.
        if returncode != 0:
            if not (log_output or '').strip():
                pieces = []
                if stdout and stdout.strip():
                    pieces.append(f"mock stdout:\n{stdout.strip()}")
                if stderr and stderr.strip():
                    pieces.append(f"mock stderr:\n{stderr.strip()}")
                if pieces:
                    log_output = "\n\n".join(pieces)
            if not (root_log_output or '').strip() and stderr and stderr.strip():
                root_log_output = f"mock stderr:\n{stderr.strip()}"

        # Auto-retry path for modern Rust packages when distro rust/cargo is too old.
        required_rust = self._detect_required_rustc_version(
            (log_output or '') + "\n" + (root_log_output or '')
        )
        if returncode != 0 and required_rust:
            logger.info(
                f"Detected rustc minimum version requirement ({required_rust}) "
                f"for {Path(srpm_path).name}; attempting toolchain upgrade + retry"
            )
            if self._provision_newer_rust_toolchain(target, arch, unique_ext, required_rust):
                run_started_at = time.time()
                returncode, stdout, stderr = self._run_mock_command(
                    args, timeout=self.build_timeout, memory_limit=self.memory_limit
                )
                log_output, root_log_output, state_log_output = _read_mock_logs(run_started_at)
            else:
                logger.warning("Rust toolchain provision failed; returning original build failure")

        build_duration = int(time.time() - start_time)

        # ------------------------------------------------------------------ #
        # Chroot cleanup for unique builds.                                  #
        #                                                                    #
        # We use --uniqueext to isolate concurrent builds. Some mock versions #
        # can leave both target-<uniqueext> and target-bootstrap-<uniqueext>  #
        # roots behind unless we scrub all artifacts for that unique suffix.  #
        # ------------------------------------------------------------------ #
        logger.info(f"Scrubbing unique mock roots: {target}-{unique_ext}")

        # First attempt: full scrub for this unique suffix (preferred).
        scrub_all_args = [
            '-r', target,
            '--arch', arch,
            '--uniqueext', unique_ext,
            '--scrub=all',
        ]
        rc_all, _, _ = self._run_mock_command(scrub_all_args, timeout=600)

        if rc_all == 0:
            logger.info(f"Scrubbed unique build/bootstrap roots for {unique_ext}")
        else:
            # Fallback for environments where --scrub=all may be restricted.
            logger.warning(
                f"Full scrub failed for {unique_ext} (rc={rc_all}); falling back to chroot scrub"
            )
            scrub_args = [
                '-r', target,
                '--arch', arch,
                '--uniqueext', unique_ext,
                '--scrub=chroot',
            ]
            rc, _, _ = self._run_mock_command(scrub_args, timeout=300)
            if rc == 0:
                logger.info(f"Fallback scrubbed build chroot for {unique_ext}")
            else:
                logger.warning(f"Fallback scrub failed for {unique_ext} (rc={rc})")

        # ------------------------------------------------------------------ #
        # Resultdir cleanup — keep RPMs/SRPMs only; everything else           #
        # (build.log, root.log, state.log, hw_info.log, dnf*.log …) is        #
        # already stored in the database via BuildResult and can be removed.  #
        # ------------------------------------------------------------------ #
        try:
            for f in Path(output_dir).iterdir():
                if f.is_file() and f.suffix != '.rpm':
                    try:
                        f.unlink()
                        logger.debug(f"Removed build file: {f.name}")
                    except Exception as _e:
                        logger.warning(f"Could not remove {f.name}: {_e}")
        except Exception as _e:
            logger.warning(f"Resultdir cleanup failed: {_e}")

        if returncode == 0:
            # Find built RPMs (exclude SRPM)
            rpm_files = [
                str(f) for f in Path(output_dir).glob('*.rpm')
                if not f.name.endswith('.src.rpm')
            ]

            return BuildResult(
                success=True,
                rpm_paths=rpm_files,
                log_output=log_output,
                root_log_output=root_log_output,
                state_log_output=state_log_output,
                build_duration=build_duration
            )
        else:
            error_message = f"Mock build failed with code {returncode}"
            resource_failure = ''
            if stderr == "Command timed out":
                error_message = f"Build timed out after {self.build_timeout // 60} minutes"
                resource_failure = 'timeout'
            return BuildResult(
                success=False,
                error_message=error_message,
                resource_failure=resource_failure,
                log_output=log_output,
                root_log_output=root_log_output,
                state_log_output=state_log_output,
                build_duration=build_duration
            )
    
    def clean_buildroot(self, target: str, arch: str) -> bool:
        """Clean mock buildroot"""
        args = [
            '-r', target,
            '--arch', arch,
            '--clean',
        ]
        
        returncode, _, _ = self._run_mock_command(args, timeout=300)
        return returncode == 0
    
    def get_mock_config_path(self, target: str) -> Optional[str]:
        """Get path to mock configuration file"""
        config_file = Path(self.mock_config_dir) / f"{target}.cfg"
        if config_file.exists():
            return str(config_file)
        return None
