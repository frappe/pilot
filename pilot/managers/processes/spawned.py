from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

# Names the bench in the environment of every process its development runner starts.
RUNNER_VARIABLE = "PILOT_RUNNER_BENCH"


def read_ps(pid: int, *fields: str) -> str:
    """The fields of a process, or an empty string when it is gone. BSD ps takes the rest
    of an argument after `=` as a header, so each field needs its own -o."""
    options = [option for field in fields for option in ("-o", f"{field}=")]
    environment = {**os.environ, "LC_ALL": "C", "TZ": "UTC"}
    try:
        result = subprocess.run(
            ["ps", "-ww", *options, "-p", str(pid)], capture_output=True, text=True, env=environment
        )
    except FileNotFoundError:
        return ""
    return result.stdout.strip()


def read_start(pid: int) -> str:
    """When the process started, exact enough to tell it from a later one with the same pid.
    On Linux, ps derives the time from the clock, which can be adjusted, so this reads the ticks."""
    if sys.platform != "linux":
        return " ".join(read_ps(pid, "lstart").split())
    try:
        ticks = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19]
        return f"{Path('/proc/sys/kernel/random/boot_id').read_text().strip()} {ticks}"
    except OSError:
        return ""


def is_running(pid: int) -> bool:
    """Whether the process exists and has not exited. A zombie has."""
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return not read_ps(pid, "stat").startswith("Z")


class PidFile:
    """Records a process as its pid and its start, because pids are reused."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def write(self, pid: int) -> None:
        """Record a process that exists now."""
        self.path.write_text(f"{pid}\n{read_start(pid)}\n")

    @property
    def record(self) -> tuple[int, str] | None:
        """The recorded pid and start. The start is empty in a file of an older Pilot."""
        try:
            pid, _, start = self.path.read_text().strip().partition("\n")
            return (int(pid), start.strip()) if int(pid) > 0 else None
        except (ValueError, OSError):
            return None

    @property
    def pid(self) -> int | None:
        """The pid while the recorded process runs."""
        if self.record is None:
            return None
        pid, start = self.record
        return pid if start and read_start(pid) == start and is_running(pid) else None

    @property
    def is_dead(self) -> bool:
        """Whether the file is there but its process is not."""
        return self.path.exists() and self.pid is None

    @property
    def legacy_runner_pid(self) -> int | None:
        """The pid of a runner that an older Pilot started, which recorded no start. It is a pilot
        command that started before the file was written; a process with a reused pid started later."""
        if self.record is None or self.record[1] or not is_running(self.record[0]):
            return None
        pid = self.record[0]
        elapsed = read_ps(pid, "etime")
        if not elapsed or "pilot" not in [Path(word).name for word in read_ps(pid, "args").split()]:
            return None
        try:
            offset = time.time() - parse_elapsed_time(elapsed) - self.path.stat().st_mtime
        except FileNotFoundError:
            return None
        # ps leaves out the fraction of a second.
        return pid if offset <= 1 else None

    def get_group(self, bench_root: Path) -> int | None:
        """The process group of the recorded process while it has members. When its leader is
        gone, a member must carry the bench in its environment."""
        if self.pid:
            return self.pid
        if self.record is None or not self.record[1]:
            return None
        group = self.record[0]
        if read_start(group) or not signal_group(group, 0):
            return None
        marker = f"{RUNNER_VARIABLE}={bench_root}"
        return group if any(has_variable(pid, marker) for pid in get_members(group)) else None


def parse_elapsed_time(value: str) -> int:
    """The seconds in [[dd-]hh:]mm:ss. macOS has no field that prints seconds."""
    days, _, clock = value.rpartition("-")
    seconds = 0
    for part in clock.split(":"):
        seconds = seconds * 60 + int(part)
    return int(days or 0) * 86400 + seconds


def get_members(group: int) -> list[int]:
    """The pids in a process group."""
    try:
        result = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "pgid="], capture_output=True, text=True)
    except FileNotFoundError:
        return []
    rows = [line.split() for line in result.stdout.splitlines()]
    return [int(pid) for pid, process_group in rows if int(process_group) == group]


def has_variable(pid: int, assignment: str) -> bool:
    """Whether the process started with this NAME=value in its environment."""
    if sys.platform != "linux":
        result = subprocess.run(
            ["ps", "-E", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True
        )
        return f" {assignment} " in f"{result.stdout.strip()} "
    try:
        return assignment.encode() in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return False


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


@contextmanager
def locked_file(path: Path, timeout: float, is_blocked: Callable[[], bool] = lambda: False) -> Iterator[None]:
    """Hold an exclusive lock on the file. Raise TimeoutError when another process still has
    it, or `is_blocked` still holds, after the timeout."""
    with path.open("a") as lock:
        deadline = time.monotonic() + timeout
        while is_blocked() or not _try_lock(lock.fileno()):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{path} is locked")
            time.sleep(0.05)
        yield


def _try_lock(descriptor: int) -> bool:
    """Lock the file now, or return False."""
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True
