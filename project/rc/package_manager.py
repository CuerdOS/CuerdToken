#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# package_manager.py — CuerdToken package-manager abstraction layer

import os
import re
import signal
import subprocess
from functools import lru_cache


# ── Helpers ────────────────────────────────────────────────────────────────

class CommandResult:
    """Lightweight result container for package operations."""

    __slots__ = ('success', 'message', 'details')

    def __init__(self, success: bool, message: str, details: dict | None = None):
        self.success = success
        self.message = message
        self.details: dict = details or {}

    def __bool__(self) -> bool:
        return self.success

    def __repr__(self) -> str:
        return f"CommandResult(success={self.success!r}, message={self.message!r})"


def safe_kill(process: subprocess.Popen) -> None:
    """Terminate an entire process group gracefully, then forcefully."""
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except Exception as exc:
        print(f"[package_manager] safe_kill: {exc}")


# ── Detection ──────────────────────────────────────────────────────────────

@lru_cache(maxsize=1)
def detect_package_manager() -> str:
    """Return 'xbps', 'apt', or 'unknown'."""
    for mgr, cmd in (('xbps', 'xbps-install'), ('apt', 'apt')):
        try:
            result = subprocess.run(
                ['which', cmd],
                capture_output=True,
                timeout=2,
            )
            if result.returncode == 0:
                return mgr
        except Exception:
            pass
    return 'unknown'


def is_xbps() -> bool:
    return detect_package_manager() == 'xbps'


def is_apt() -> bool:
    return detect_package_manager() == 'apt'


# ── Low-level command runner ───────────────────────────────────────────────

def run_command(
    command: str,
    update_progress,
    password: str | None = None,
) -> CommandResult:
    """Run *command* in a shell, calling *update_progress(float, str)* for
    each output line.  Returns False from the callback to cancel."""

    if password and 'pkexec' in command:
        command = f"echo '{password}' | sudo -S {command.replace('pkexec', '').strip()}"

    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=True,
        universal_newlines=True,
        start_new_session=True,
    )

    lines: list[str] = []
    current_progress = 0.0
    cancelled = False

    if process.stdout:
        for output in process.stdout:
            output = output.strip()
            if not output:
                continue
            lines.append(output)
            current_progress = min(current_progress + 0.01, 0.99)
            if not update_progress(current_progress, output):
                safe_kill(process)
                cancelled = True
                break

    if cancelled:
        return CommandResult(False, "Operation cancelled")

    process.wait()
    stderr_text = (process.stderr.read() if process.stderr else '').strip()

    if process.returncode == 0:
        return CommandResult(True, "Command completed", {"output": lines})
    return CommandResult(
        False,
        f"Command failed (exit {process.returncode}): {stderr_text}",
        {"output": lines},
    )


# ── APT helpers ────────────────────────────────────────────────────────────

_APT_ENV = {
    **os.environ,
    'DEBIAN_FRONTEND': 'noninteractive',
    'LC_ALL': 'C',
    'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
}


def update_repos(update_progress, password: str | None = None) -> CommandResult:
    """Run apt-get update."""
    cmd = 'pkexec /usr/bin/apt-get update -y'
    return run_command(cmd, update_progress, password)


def upgrade_packages(update_progress, password: str | None = None) -> CommandResult:
    """Upgrade all apt packages."""
    opts = '-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold'
    cmd = f'pkexec /usr/bin/apt-get upgrade -y {opts}'
    return run_command(cmd, update_progress, password)


def clean_apt_cache(update_progress, password: str | None = None) -> CommandResult:
    cmd = 'pkexec /usr/bin/apt-get clean && pkexec /usr/bin/apt-get autoclean'
    return run_command(cmd, update_progress, password)


def apt_autoremove(update_progress, password: str | None = None) -> CommandResult:
    cmd = 'pkexec /usr/bin/apt-get autoremove -y'
    return run_command(cmd, update_progress, password)


def parse_upgrade_output(lines: list[str]) -> dict:
    """Extract upgrade statistics from apt-get output lines."""
    stats = {'upgraded': 0, 'newly_installed': 0, 'to_remove': 0, 'not_upgraded': 0}
    for line in lines:
        m = re.search(
            r'(\d+)\s+upgraded,\s+(\d+)\s+newly installed,\s+(\d+)\s+to remove',
            line,
        )
        if m:
            stats['upgraded']         = int(m.group(1))
            stats['newly_installed']  = int(m.group(2))
            stats['to_remove']        = int(m.group(3))
    return stats


# ── XBPS helpers ──────────────────────────────────────────────────────────

# xbps-install -Sun output formats:
#
#   New package:
#     pkg-name-1.2.3_1 arch size [flags]
#
#   Update (two-field):
#     pkg-name update 1.0.0_1 1.2.3_1
#
#   The simplest reliable parse: split the first token as name-version,
#   then look for 'update' or 'install' keywords and grab both versions.

_XBPS_ENV = {**os.environ, 'LC_ALL': 'C'}


def _parse_xbps_line(line: str) -> dict | None:
    """Parse a single xbps-install -Sun output line into a dict or None."""
    line = line.strip()
    if not line or line.startswith(('[', 'Name', 'WARNING', 'ERROR')):
        return None

    parts = line.split()
    if len(parts) < 2:
        return None

    # Format: "pkg-name action old_ver new_ver [...]"
    # e.g.:   "curl update 7.88.1_2 8.5.0_1 x86_64 234KB"
    if len(parts) >= 4 and parts[1] in ('update', 'install', 'reinstall'):
        return {
            'name':            parts[0],
            'current_version': parts[2],
            'new_version':     parts[3],
            'type':            'xbps',
        }

    # Format: "pkg-name-version arch size" (new install with version in name)
    # e.g.:   "curl-8.5.0_1 x86_64 234KB"
    m = re.match(r'^(.+?)-(\d[^-]*)$', parts[0])
    if m:
        return {
            'name':            m.group(1),
            'current_version': 'new',
            'new_version':     m.group(2),
            'type':            'xbps',
        }

    # Fallback: first token is the package name
    return {
        'name':            parts[0],
        'current_version': 'installed',
        'new_version':     'available',
        'type':            'xbps',
    }


def get_xbps_updates() -> list[dict]:
    """Return a list of update dicts using xbps-install -Sun.

    Exit codes:
        0  — nothing to update
        1  — packages available to update
        other — error
    """
    updates: list[dict] = []
    try:
        result = subprocess.run(
            ['xbps-install', '-Sun'],
            capture_output=True,
            text=True,
            timeout=60,
            env=_XBPS_ENV,
        )
        if result.returncode not in (0, 1):
            print(
                f"[XBPS] xbps-install -Sun returned {result.returncode}: "
                f"{result.stderr.strip()}"
            )
            return updates

        for line in result.stdout.strip().splitlines():
            entry = _parse_xbps_line(line)
            if entry:
                updates.append(entry)

        print(f"[XBPS] Found {len(updates)} updates")
    except subprocess.TimeoutExpired:
        print("[XBPS] Timeout while checking for updates (xbps-install -Sun)")
    except FileNotFoundError:
        print("[XBPS] xbps-install not found")
    except Exception as exc:
        print(f"[XBPS] Unexpected error in get_xbps_updates: {exc}")
    return updates


def sync_xbps_repos(update_progress, password: str | None = None) -> CommandResult:
    """Synchronise XBPS remote repositories (xbps-install -S)."""
    auth = f"echo {repr(password)} | sudo -S" if password else 'pkexec'
    cmd  = f"{auth} /usr/bin/xbps-install -S"
    return run_command(cmd, update_progress)


def upgrade_xbps_packages(update_progress, password: str | None = None) -> CommandResult:
    """Upgrade all available XBPS packages (xbps-install -Su)."""
    auth = f"echo {repr(password)} | sudo -S" if password else 'pkexec'
    cmd  = f"{auth} /usr/bin/xbps-install -Su"
    return run_command(cmd, update_progress)


def install_xbps_packages(
    packages: list[str],
    update_progress,
    password: str | None = None,
) -> CommandResult:
    """Install or upgrade specific XBPS packages by name."""
    if not packages:
        return CommandResult(False, "No packages specified")
    auth = f"echo {repr(password)} | sudo -S" if password else 'pkexec'
    pkgs = ' '.join(packages)
    cmd  = f"{auth} /usr/bin/xbps-install -uy {pkgs}"
    return run_command(cmd, update_progress)


def update_xbps_all(update_progress, password: str | None = None) -> CommandResult:
    """Sync repos then upgrade all packages — two clear steps with progress."""
    auth = f"echo {repr(password)} | sudo -S" if password else 'pkexec'

    # ── Step 1: sync repos (weight 20 %) ──────────────────────────────────
    sync_cmd = f"{auth} /usr/bin/xbps-install -S"
    process  = subprocess.Popen(
        sync_cmd, shell=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        universal_newlines=True, start_new_session=True,
    )
    lines: list[str] = []
    cancelled = False
    progress  = 0.0

    if process.stdout:
        for output in process.stdout:
            output = output.strip()
            if not output:
                continue
            lines.append(output)
            progress = min(progress + 0.02, 0.19)
            if not update_progress(progress, f"[sync] {output}"):
                safe_kill(process)
                cancelled = True
                break

    if cancelled:
        return CommandResult(False, "Operation cancelled")

    process.wait()
    if process.returncode not in (0, 1):
        stderr_text = (process.stderr.read() if process.stderr else '').strip()
        return CommandResult(
            False,
            f"Repository sync failed (exit {process.returncode}): {stderr_text}",
        )

    # ── Step 2: upgrade all (weight 80 %) ─────────────────────────────────
    upgrade_cmd = f"{auth} /usr/bin/xbps-install -Su"
    process2    = subprocess.Popen(
        upgrade_cmd, shell=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        universal_newlines=True, start_new_session=True,
    )
    progress = 0.20

    if process2.stdout:
        for output in process2.stdout:
            output = output.strip()
            if not output:
                continue
            lines.append(output)
            progress = min(progress + 0.01, 0.99)
            if not update_progress(progress, output):
                safe_kill(process2)
                cancelled = True
                break

    if cancelled:
        return CommandResult(False, "Operation cancelled")

    process2.wait()
    stderr_text2 = (process2.stderr.read() if process2.stderr else '').strip()

    upgraded = sum(1 for ln in lines if 'Updating' in ln or 'Installing' in ln)

    if process2.returncode in (0, 1):
        return CommandResult(
            True, "XBPS update completed",
            {"output": lines, "upgraded": upgraded},
        )
    return CommandResult(
        False,
        f"XBPS upgrade failed (exit {process2.returncode}): {stderr_text2}",
    )


def clean_xbps_cache(update_progress, password: str | None = None) -> CommandResult:
    auth = f"echo {repr(password)} | sudo -S" if password else 'pkexec'
    cmd  = f"{auth} /usr/bin/xbps-remove --clean-cache -y"
    return run_command(cmd, update_progress)


def xbps_autoremove(update_progress, password: str | None = None) -> CommandResult:
    auth = f"echo {repr(password)} | sudo -S" if password else 'pkexec'
    cmd  = f"{auth} /usr/bin/xbps-remove -Oo"
    return run_command(cmd, update_progress)


def build_xbps_install_cmds(updates: list[dict]) -> list[list[str]]:
    """Return the list[list[str]] commands needed to install *updates* via XBPS.

    For a full upgrade (all xbps packages) we use -Su.
    Named packages get installed individually via -uy <pkg>.
    Flatpak entries are excluded (handled separately by the caller).
    """
    xbps_pkgs = [u['name'] for u in updates if u.get('type') == 'xbps']
    if not xbps_pkgs:
        return []
    # Use -Su to upgrade all rather than listing packages individually —
    # this avoids dependency resolution issues when many packages are selected.
    return [['xbps-install', '-Su']]


# ── High-level operations ──────────────────────────────────────────────────

def update_all(update_progress, password: str | None = None) -> CommandResult:
    """Update repos + upgrade packages (+ Flatpak if available)."""
    pkg_mgr = detect_package_manager()

    if pkg_mgr == 'xbps':
        commands = [
            ('pkexec /usr/bin/xbps-install -Su', 'Updating XBPS packages', 0.80),
            ('flatpak update -y',                 'Updating Flatpak',       0.20),
        ]
    else:
        commands = [
            (None,                                 'Updating repositories',  0.15),
            ('pkexec /usr/bin/apt-get upgrade -y', 'Upgrading packages',     0.70),
            ('flatpak update -y',                  'Updating Flatpak',       0.15),
        ]

    total_stats: dict = {
        'upgraded': 0, 'newly_installed': 0, 'to_remove': 0, 'flatpak_updated': 0,
    }
    base_progress = 0.0

    for cmd, _label, weight in commands:
        def _cb(p, s, _b=base_progress, _w=weight):
            return update_progress(_b + p * _w, s)

        if cmd is None:
            result = update_repos(_cb, password)
        else:
            result = run_command(cmd, _cb, password)

        if not result:
            if cmd and 'flatpak' in cmd.lower():
                base_progress += weight
                continue
            return result

        if cmd and 'upgrade' in cmd:
            total_stats.update(parse_upgrade_output(result.details.get('output', [])))
        elif cmd and 'flatpak' in cmd:
            total_stats['flatpak_updated'] = sum(
                1 for l in result.details.get('output', []) if 'Installing' in l
            )
        elif cmd is None:
            total_stats['upgraded'] = result.details.get('upgraded', 0)
        base_progress += weight

    return CommandResult(True, "Update completed", total_stats)


def full_system_upgrade(update_progress, password: str | None = None) -> CommandResult:
    """Full dist-upgrade for APT; full sync+upgrade for XBPS."""
    if is_xbps():
        return update_xbps_all(update_progress, password)

    commands = [
        (None,                                        'Updating repositories',          0.15),
        ('pkexec /usr/bin/apt-get dist-upgrade -y',   'Performing distribution upgrade', 0.60),
        ('pkexec /usr/bin/apt-get autoremove -y',      'Removing unnecessary packages',   0.15),
        ('flatpak update -y',                          'Updating Flatpak applications',   0.10),
    ]

    total_stats: dict = {
        'upgraded': 0, 'newly_installed': 0, 'to_remove': 0,
        'flatpak_updated': 0, 'autoremoved': 0,
    }
    base_progress = 0.0

    for cmd, _label, weight in commands:
        def _cb(p, s, _b=base_progress, _w=weight):
            return update_progress(_b + p * _w, s)

        result = update_repos(_cb, password) if cmd is None else run_command(cmd, _cb, password)

        if not result:
            if cmd and 'flatpak' in cmd.lower():
                base_progress += weight
                continue
            return CommandResult(False, f"Failed at: {_label}", total_stats)

        if cmd and 'dist-upgrade' in cmd:
            total_stats.update(parse_upgrade_output(result.details.get('output', [])))
        elif cmd and 'autoremove' in cmd:
            total_stats['autoremoved'] = sum(
                1 for l in result.details.get('output', []) if 'Removing' in l
            )
        elif cmd and 'flatpak' in cmd:
            total_stats['flatpak_updated'] = sum(
                1 for l in result.details.get('output', []) if 'Installing' in l
            )
        base_progress += weight

    return CommandResult(True, "Full system upgrade completed", total_stats)


def remove_old_kernels(update_progress, password: str | None = None) -> CommandResult:
    """Remove old kernel packages (APT/Debian only)."""
    if is_xbps():
        return CommandResult(
            True,
            "Kernel management not needed on XBPS (handled automatically)",
            {"removed": 0},
        )

    import platform
    update_progress(0.1, "Getting current kernel version...")
    current_kernel = platform.uname().release

    update_progress(0.2, "Finding kernel packages...")
    result = subprocess.run(
        ['dpkg', '--list', 'linux-image-*', 'linux-headers-*'],
        capture_output=True, text=True,
    )

    all_kernels: list[str] = []
    for line in result.stdout.splitlines():
        if line.startswith('ii'):
            parts = line.split()
            if len(parts) >= 2 and re.match(r'linux-(image|headers)-\d', parts[1]):
                all_kernels.append(parts[1])

    kernel_versions: dict[str, list[str]] = {}
    for pkg in all_kernels:
        m = re.search(r'(\d+\.\d+\.\d+-\d+)', pkg)
        if m:
            kernel_versions.setdefault(m.group(1), []).append(pkg)

    sorted_versions = sorted(
        kernel_versions,
        key=lambda v: [int(x) for x in re.findall(r'\d+', v)],
    )
    keep_versions = set(sorted_versions[-2:])

    to_keep: list[str] = []
    to_remove: list[str] = []
    for ver, pkgs in kernel_versions.items():
        if ver in keep_versions or current_kernel.startswith(ver):
            to_keep.extend(pkgs)
        else:
            to_remove.extend(pkgs)

    if not to_remove:
        return CommandResult(True, "No old kernels to remove", {"removed": 0})

    update_progress(0.5, "Removing old kernels...")
    rm = run_command(
        f"pkexec /usr/bin/apt-get purge -y {' '.join(to_remove)}",
        lambda p, s: update_progress(0.5 + p * 0.3, s),
        password,
    )
    if not rm:
        return CommandResult(False, "Failed to remove old kernels")

    update_progress(0.8, "Updating GRUB configuration...")
    run_command(
        'pkexec update-grub',
        lambda p, s: update_progress(0.8 + p * 0.1, s),
        password,
    )

    update_progress(0.9, "Cleaning up...")
    run_command(
        'pkexec /usr/bin/apt-get autoremove -y',
        lambda p, s: update_progress(0.9 + p * 0.1, s),
        password,
    )

    return CommandResult(
        True,
        f"Removed {len(to_remove)} old kernel packages",
        {"removed": len(to_remove), "kept": len(to_keep), "removed_packages": to_remove},
    )
