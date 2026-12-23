from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.core.build_memory import (
    BUILD_SWAP_BELOW_MB,
    BUILD_SWAP_HELPER,
    BUILD_SWAP_MB,
    available_memory_mb,
    free_swap_mb,
)
from pilot.exceptions import BenchError

if TYPE_CHECKING:
    from pilot.managers.standby import Standby

# What the build writes: the new frontend, and the packages the release adds or replaces.
BUILD_DISK_BYTES = 1024**3
# Above this the build and a second set of processes would slow every site down.
MAX_LOAD_PER_CPU = 2


class NoRoomError(BenchError):
    """The server is too short of memory or too busy to run a second copy of the bench now."""


class UpdateRoom:
    """Whether the server can run a second copy of a bench while it builds a release. A maintenance update
    needs less, as the sites are closed then."""

    cgroup_root = Path("/sys/fs/cgroup")

    def __init__(self, standby: "Standby") -> None:
        self.standby = standby
        self.bench = standby.bench

    def ensure_disk_space(self) -> None:
        """Raise when the disk cannot hold the copy, the build and the backups."""
        from pilot.core.site.backups import ensure_free_space

        backups = sum(
            site.backups.estimated_database_size
            for site in self.bench.sites()
            if not site.backups.is_streaming_supported
        )
        needed = backups + self.standby.estimated_size + BUILD_DISK_BYTES
        ensure_free_space(self.bench.path, needed, "a copy of the apps, the build and the backups")

    def ensure_memory(self) -> None:
        """Raise when the copy and the build would not fit in memory. The kernel would then kill something."""
        needed = self.copy_memory_mb + (self.bench.config.build.memory_limit_mb or BUILD_SWAP_BELOW_MB)
        free = available_memory_mb() + self.build_swap_mb
        if free < needed:
            raise NoRoomError(
                f"Not enough memory: a second copy of the bench and the build need about {needed} MB, "
                f"and {free} MB is free, swap included."
            )

    def ensure_not_busy(self) -> None:
        """Raise when the processors have been busy for minutes."""
        from pilot.managers.platform import HostPlatform

        cpus, load = HostPlatform().available_cpu_count, os.getloadavg()[1]
        if load > cpus * MAX_LOAD_PER_CPU:
            raise NoRoomError(f"The server is busy: a load of {load:.1f} on {cpus} CPUs. Try again later.")

    @property
    def build_swap_mb(self) -> int:
        """The free swap, with the file that Pilot's helper adds while a build runs."""
        swap = free_swap_mb()
        return swap + BUILD_SWAP_MB if BUILD_SWAP_HELPER.exists() and swap < BUILD_SWAP_MB else swap

    @property
    def copy_memory_mb(self) -> int:
        """The memory the bench's web process and workers hold now, without files that both copies share."""
        manager = self.standby.manager
        states = manager.get_process_states(self.standby.copied_definitions)
        return sum(self.get_unit_memory(state.pid) for state in states.values() if state.pid) // 1024**2

    def get_unit_memory(self, pid: int) -> int:
        """The anonymous memory of every process in the main process's unit; 0 when it just ended."""
        try:
            group = Path(f"/proc/{pid}/cgroup").read_text().strip().rpartition("::/")[2]
            stat = (self.cgroup_root / group / "memory.stat").read_text()
        except OSError:
            return 0
        return next(int(line.split()[1]) for line in stat.splitlines() if line.startswith("anon "))
