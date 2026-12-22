from __future__ import annotations

import os
import signal
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ProcessStatus:
    group: int
    state: str
    age: int

    @classmethod
    def read(cls, pid: int) -> "ProcessStatus | None":
        """The status of a process, or None when it is gone."""
        try:
            result = subprocess.run(
                ["ps", "-o", "pgid=,stat=,etime=", "-p", str(pid)], capture_output=True, text=True
            )
        except FileNotFoundError:
            return None
        fields = result.stdout.split()
        if result.returncode or len(fields) != 3:
            return None
        return cls(int(fields[0]), fields[1], parse_elapsed_time(fields[2]))

    @property
    def is_zombie(self) -> bool:
        """Whether the process exited and its parent has not collected it."""
        return self.state.startswith("Z")


def parse_elapsed_time(value: str) -> int:
    """The seconds in [[dd-]hh:]mm:ss. macOS has no field that prints seconds."""
    days, _, clock = value.rpartition("-")
    seconds = 0
    for part in clock.split(":"):
        seconds = seconds * 60 + int(part)
    return int(days or 0) * 86400 + seconds


class PidFile:
    """A pid file and the process it names. Pids are reused, so a live pid alone does
    not prove that the process is the one that was recorded."""

    # ps reports whole seconds, and the file is written just after the process starts.
    tolerance_seconds = 5

    def __init__(self, path: Path) -> None:
        self.path = path

    @property
    def live_pid(self) -> int | None:
        """The pid in the file while a process with that pid exists."""
        try:
            pid = int(self.path.read_text().strip())
            if pid <= 0:
                return None
            os.kill(pid, 0)
        except (ValueError, OSError):
            return None
        return pid

    @property
    def is_dead(self) -> bool:
        """Whether the file names a process that is gone or is an unreaped zombie."""
        if not self.path.exists():
            return False
        pid = self.live_pid
        status = ProcessStatus.read(pid) if pid else None
        return pid is None or (status is not None and status.is_zombie)

    @property
    def older_pid(self) -> int | None:
        """The live pid when its process started before the file was written. A process
        that reused the pid started after it."""
        pid = self.live_pid
        status = ProcessStatus.read(pid) if pid else None
        if status is None or status.is_zombie:
            return None
        return pid if self._get_start_offset(status) <= 2 else None

    @property
    def spawned_pid(self) -> int | None:
        """The live pid when it leads its own group and started as the file was written,
        as the processes of the development runner do."""
        pid = self.live_pid
        status = ProcessStatus.read(pid) if pid else None
        if status is None or status.group != pid:
            return None
        return pid if abs(self._get_start_offset(status)) < self.tolerance_seconds else None

    def _get_start_offset(self, status: ProcessStatus) -> float:
        """Seconds from the write of the file to the start of the process."""
        try:
            return time.time() - status.age - self.path.stat().st_mtime
        except FileNotFoundError:
            return float("inf")


def signal_group(group: int, number: int) -> bool:
    """Signal a process group. False when none of our processes is left in it."""
    try:
        os.killpg(group, number)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def stop_groups(
    groups: Iterable[int], grace_seconds: float, reap: Callable[[], object] = lambda: None
) -> None:
    """SIGTERM process groups, then SIGKILL those with a member left after the grace
    period. A leader can exit before its children, so the whole group counts. `reap`
    collects exited children, which would otherwise keep their group alive."""
    remaining = list(groups)
    for number in (signal.SIGTERM, signal.SIGKILL):
        remaining = [group for group in remaining if signal_group(group, number)]
        deadline = time.monotonic() + grace_seconds
        while remaining and time.monotonic() < deadline:
            reap()
            remaining = [group for group in remaining if signal_group(group, 0)]
            if remaining:
                time.sleep(0.05)
    reap()
