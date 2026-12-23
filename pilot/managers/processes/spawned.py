from __future__ import annotations

import ctypes
import fcntl
import os
import signal
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

# Names the bench in the environment of every process its development runner starts.
RUNNER_VARIABLE = "PILOT_RUNNER_BENCH"
# Names the bench in the environment of its setup wizard, which has no pid file.
WIZARD_VARIABLE = "PILOT_WIZARD_BENCH"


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
    """When the process started, exact enough to tell it from a later one with the same pid, or an
    empty string when it is gone. On Linux, ps derives the time from the clock, which can be
    adjusted, so this reads the ticks. On macOS, ps leaves out the microseconds."""
    if sys.platform == "darwin":
        return _read_macos_start(pid)
    if sys.platform != "linux":
        return " ".join(read_ps(pid, "lstart").split())
    try:
        ticks = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19]
        return f"{Path('/proc/sys/kernel/random/boot_id').read_text().strip()} {ticks}"
    except OSError:
        return ""


def _read_macos_start(pid: int) -> str:
    """The start from proc_pidinfo, whose struct proc_bsdinfo ends with the seconds and
    microseconds. See bsd/sys/proc_info.h in xnu."""
    process_info, include_zombies = 3, 1
    information = ctypes.create_string_buffer(136)
    size = ctypes.CDLL(None).proc_pidinfo(
        pid, process_info, ctypes.c_uint64(include_zombies), information, len(information)
    )
    if size != len(information):
        return ""
    seconds, microseconds = struct.unpack_from("=QQ", information, 120)
    return f"{seconds}.{microseconds:06}"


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
        pid, start = self.record or (0, "")
        return pid if start and read_start(pid) == start and is_running(pid) else None

    @property
    def is_dead(self) -> bool:
        """Whether the file is there but its process is not."""
        return self.path.exists() and self.pid is None

    @property
    def legacy_pid(self) -> int | None:
        """The live pid in a file of an older Pilot, which recorded no start, unless the process
        started after the file was written. It is probably the recorded process, but that is not
        certain enough to signal it."""
        pid, start = self.record or (0, "")
        if not pid or start or not is_running(pid):
            return None
        elapsed = read_ps(pid, "etime")
        try:
            offset = time.time() - parse_elapsed_time(elapsed) - self.path.stat().st_mtime
        except (FileNotFoundError, ValueError):
            return None
        # ps leaves out the fraction of a second.
        return pid if offset <= 1 else None

    @property
    def group(self) -> int | None:
        """The process group that the recorded process leads, while a member of it runs."""
        pid, start = self.record or (0, "")
        # A pid is reused only once its old group is empty.
        if start:
            is_reused = read_start(pid) not in ("", start)
        else:
            is_reused = pid > 0 and is_running(pid) and self.legacy_pid is None
        return pid if pid and not is_reused and is_group_running(pid) else None

    def is_group_of(self, bench_root: Path) -> bool:
        """Whether the group certainly belongs to the bench: its leader is the recorded process, or
        a member carries the bench in its environment."""
        pid, start = self.record or (0, "")
        if not start:
            return False
        marker = f"{RUNNER_VARIABLE}={bench_root}"
        return read_start(pid) == start or any(has_variable(member, marker) for member in get_members(pid))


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


def find_pids(*parts: str) -> set[int]:
    """The processes of this user whose command line contains every part."""
    try:
        command = ["ps", "-ww", "-U", str(os.getuid()), "-o", "pid=", "-o", "args="]
        result = subprocess.run(command, capture_output=True, text=True, errors="replace")
    except FileNotFoundError:
        return set()
    rows = [line.strip().partition(" ") for line in result.stdout.splitlines()]
    return {
        int(pid) for pid, _, arguments in rows if pid.isdigit() and all(part in arguments for part in parts)
    }


def has_variable(pid: int, assignment: str) -> bool:
    """Whether the process started with this NAME=value in its environment."""
    try:
        if sys.platform == "darwin":
            environment = _read_macos_environment(pid)
        else:
            environment = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    except OSError:
        return False
    return assignment.encode() in environment


def _read_macos_environment(pid: int) -> list[bytes]:
    """The environment from sysctl. ps prints it on one line with the arguments, where an argument
    can look like a variable."""
    control, process_arguments = 1, 49
    name = (ctypes.c_int * 3)(control, process_arguments, pid)
    information = ctypes.create_string_buffer(1024 * 1024)
    size = ctypes.c_size_t(len(information))
    if ctypes.CDLL(None).sysctl(name, len(name), information, ctypes.byref(size), None, ctypes.c_size_t(0)):
        return []
    return parse_process_arguments(information.raw[: size.value])


def parse_process_arguments(information: bytes) -> list[bytes]:
    """The environment in the result of KERN_PROCARGS2: the number of arguments, the path of the
    program with padding, the arguments, the environment, and an empty string."""
    if len(information) < 4:
        return []
    (count,) = struct.unpack_from("=i", information)
    strings = information[4:].partition(b"\0")[2].lstrip(b"\0").split(b"\0")
    environment = strings[count:]
    return environment[: environment.index(b"")] if b"" in environment else environment


def signal_group(group: int, number: int) -> bool:
    """Signal a process group. False when it is gone. On macOS, a group whose last process is
    exiting refuses a signal as if it were another user's, so a refusal does not mean gone."""
    try:
        os.killpg(group, number)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def is_group_running(group: int) -> bool:
    """Whether a process of this user in the group runs. Zombies that nothing collects do not count."""
    if not signal_group(group, 0):
        return False
    command = ["ps", "-A", "-o", "pgid=", "-o", "uid=", "-o", "stat="]
    try:
        result = subprocess.run(command, capture_output=True, text=True)
    except FileNotFoundError:
        return True
    if result.returncode != 0:
        # The group exists, and without the list nothing shows that only zombies are left.
        return True
    rows = [line.split() for line in result.stdout.splitlines()]
    return any(
        int(process_group) == group and int(user) == os.getuid() and state[0] != "Z"
        for process_group, user, state in rows
    )


def stop_groups(
    groups: Iterable[int], grace_seconds: float, reap: Callable[[], object] = lambda: None
) -> list[int]:
    """SIGTERM process groups, then SIGKILL those with a member left after the grace
    period. A leader can exit before its children, so the whole group counts. `reap`
    collects exited children. Return the groups that even SIGKILL did not end."""
    remaining = list(groups)
    for number in (signal.SIGTERM, signal.SIGKILL):
        remaining = [group for group in remaining if signal_group(group, number)]
        deadline = time.monotonic() + grace_seconds
        while remaining and time.monotonic() < deadline:
            reap()
            remaining = [group for group in remaining if is_group_running(group)]
            if remaining:
                time.sleep(0.05)
    reap()
    return remaining


@contextmanager
def locked_directory(path: Path, timeout: float) -> Iterator[None]:
    """Hold an exclusive lock on the directory itself, so that the lock outlives its deletion.
    Raise TimeoutError when another process still has it after the timeout."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        deadline = time.monotonic() + timeout
        while not _try_lock(descriptor):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{path} is locked")
            time.sleep(0.05)
        yield
    finally:
        os.close(descriptor)


def _try_lock(descriptor: int) -> bool:
    """Lock it now, or return False."""
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True
