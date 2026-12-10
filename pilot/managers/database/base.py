from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.exceptions import DatabaseError
from pilot.internal.command import run_command
from pilot.managers.packages import get_package_manager
from pilot.managers.platform import HostPlatform
from pilot.managers.systemd_user import SystemdUserMixin

if TYPE_CHECKING:
    from pilot.config import MariaDBConfig, PostgresConfig


class UserOwnedDBManager(SystemdUserMixin):
    """Shared service-control for per-user database servers."""

    _UNIT_NAME: str = ""
    _DISPLAY_NAME: str = ""
    _SYSTEM_PACKAGE: str = ""
    _BREW_FORMULA_BASE: str = ""
    _DEFAULT_VERSION: str = ""
    _START_TIMEOUT: str = ""
    config: MariaDBConfig | PostgresConfig

    def is_installed(self) -> bool:
        """Whether the database server is installed."""
        raise NotImplementedError

    def is_reachable(self) -> bool:
        """Whether the server accepts connections."""
        raise NotImplementedError

    def _total_memory_mb(self) -> int:
        """The host memory in MB, or the container's memory limit when it is lower."""
        try:
            pages = os.sysconf("SC_PHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError) as exc:
            raise DatabaseError(
                f"Could not detect total system memory for {self._DISPLAY_NAME} sizing."
            ) from exc
        total_memory_mb = pages * page_size // (1024 * 1024)
        if total_memory_mb <= 0:
            raise DatabaseError(f"Could not detect total system memory for {self._DISPLAY_NAME} sizing.")
        return min(total_memory_mb, container_memory_limit_mb() or total_memory_mb)

    def _wait_until_reachable(self, timeout: float = 30.0) -> None:
        """Wait until the server accepts connections; raise on timeout."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.is_reachable():
                return
            time.sleep(0.5)
        raise DatabaseError(f"{self._DISPLAY_NAME} did not become reachable within {timeout:.0f}s.")

    def install(self) -> None:
        """Install the database server if it is missing."""
        if self.is_installed():
            return
        if HostPlatform().is_macos:
            get_package_manager().install(self._brew_package())
            return
        raise DatabaseError(
            f"{self._DISPLAY_NAME} is not installed. Re-run install.sh as root to "
            f"install it (it provisions {self._SYSTEM_PACKAGE} for every supported "
            f"distro), or install '{self._SYSTEM_PACKAGE}' yourself."
        )

    @property
    def unit_path(self) -> Path:
        """The user systemd unit file."""
        return self.user_unit_dir / self._UNIT_NAME

    @property
    def notify_service_lines(self) -> str:
        """The server sends READY=1 once it accepts connections, so units ordered After= it start with it ready."""
        return f"Type=notify\nTimeoutStartSec={self._START_TIMEOUT}\n"

    def is_provisioned(self) -> bool:
        """A user unit means this per-user server has already been set up."""
        return self.unit_path.exists()

    def is_running(self) -> bool:
        """Whether the server runs."""
        if HostPlatform().is_macos:
            return self._is_brew_service_running()
        result = subprocess.run(
            self._systemctl("is-active", self._UNIT_NAME),
            env=self._systemctl_env(),
            capture_output=True,
            timeout=5,
        )
        return result.returncode == 0

    def start(self) -> None:
        """Start the server."""
        self._control("start")

    def restart(self) -> None:
        """Restart the server."""
        self._control("restart")

    def stop(self) -> None:
        """Stop the server."""
        self._control("stop")

    def use_notify_type(self) -> None:
        """Make an existing unit report ready. Only the file changes: the running server is not restarted."""
        if HostPlatform().is_macos or self.config.existing or not self.unit_path.exists():
            return
        current = self.unit_path.read_text()
        unit = current.replace("Type=simple\n", self.notify_service_lines)
        if unit != current:
            self.unit_path.write_text(unit)
            run_command(self._systemctl("daemon-reload"), env=self._systemctl_env())

    def enable_and_start(self) -> None:
        """Start the user unit and enable it at boot. Safe to repeat."""
        if not self.is_running():
            self._reset_failed_state()
        run_command(self._systemctl("enable", "--now", self._UNIT_NAME), env=self._systemctl_env())

    def _control(self, action: str) -> None:
        """Run a service action with brew or systemctl."""
        if HostPlatform().is_macos:
            run_command(["brew", "services", action, self._brew_package()])
        else:
            run_command(self._systemctl(action, self._UNIT_NAME), env=self._systemctl_env())

    def _reset_failed_state(self) -> None:
        """Clear a stuck failed/rate-limited unit before (re)starting it.

        A never-loaded unit makes this exit non-zero ("not loaded") - that's
        not a failure worth raising on, so this doesn't use run_command.
        """
        subprocess.run(
            self._systemctl("reset-failed", self._UNIT_NAME),
            env=self._systemctl_env(),
            capture_output=True,
            timeout=5,
        )

    def _brew_package(self) -> str:
        """The Homebrew formula to use."""
        return self._installed_brew_formula() or f"{self._BREW_FORMULA_BASE}@{self._DEFAULT_VERSION}"

    def _installed_brew_formula(self) -> str | None:
        """Return the installed Homebrew formula name, versioned or unversioned."""
        result = subprocess.run(["brew", "list", "--formula"], capture_output=True, text=True, timeout=10)
        if result.returncode != 0:
            return None
        formulae = result.stdout.split()
        if self._BREW_FORMULA_BASE in formulae:
            return self._BREW_FORMULA_BASE
        return next((f for f in formulae if f.startswith(f"{self._BREW_FORMULA_BASE}@")), None)

    def _is_brew_service_running(self) -> bool:
        """Whether the Homebrew service runs."""
        result = subprocess.run(["brew", "services", "list"], capture_output=True, text=True, timeout=10)
        for line in result.stdout.splitlines():
            parts = line.split()
            if parts and parts[0] == self._brew_package() and "started" in parts:
                return True
        return False


CGROUP_ROOT = Path("/sys/fs/cgroup")
PROCESS_CGROUP = Path("/proc/self/cgroup")


def container_memory_limit_mb() -> int | None:
    """The lowest cgroup v2 memory limit on the user manager the databases run under and the groups above it,
    such as a container's, or None without one. A limit on one unit below the manager caps only that unit."""
    limits = [limit for group in user_manager_cgroups() if (limit := cgroup_memory_max_mb(group))]
    return min(limits, default=None)


def user_manager_cgroups() -> list[Path]:
    """This process's user manager cgroup, or its own cgroup without one, and every cgroup above it."""
    try:
        entry = next(line for line in PROCESS_CGROUP.read_text().splitlines() if line.startswith("0::"))
    except (OSError, StopIteration):
        return [CGROUP_ROOT]
    parts = [part for part in entry[3:].split("/") if part]
    manager = next((index for index, part in enumerate(parts) if part.startswith("user@")), len(parts) - 1)
    group = CGROUP_ROOT.joinpath(*parts[: manager + 1])
    return [group, *(parent for parent in group.parents if parent.is_relative_to(CGROUP_ROOT))]


def cgroup_memory_max_mb(group: Path) -> int | None:
    """The cgroup's memory.max in MB, or None when it has none."""
    try:
        limit = (group / "memory.max").read_text().strip()
    except OSError:
        return None
    return int(limit) // (1024 * 1024) if limit.isdigit() else None


def pilot_module_command(module: str) -> str:
    """A systemd command line that runs a Pilot module with this Python. `-P` keeps the working directory,
    such as a user unit's home directory, off the import path."""
    return f"{shlex.quote(sys.executable).replace('%', '%%')} -P -m {module}"
