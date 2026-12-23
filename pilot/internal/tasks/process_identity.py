from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from pilot.managers.platform import HostPlatform

_LAUNCH_ID_ENV = "BENCH_TASK_LAUNCH_ID"
CALLBACK_ENV_ENTRY = "BENCH_TASK_CALLBACK=1"


class ProcessOwnership(StrEnum):
    OWNED = "owned"
    DEAD = "dead"
    STALE = "stale"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    pgid: int
    sid: int
    boot_id: str
    start_ticks: int
    uid: int
    argv_hash: str
    launch_id: str

    def to_dict(self) -> dict[str, int | str]:
        """The identity as a JSON-ready dict."""
        return {
            "pid": self.pid,
            "pgid": self.pgid,
            "sid": self.sid,
            "boot_id": self.boot_id,
            "start_ticks": self.start_ticks,
            "uid": self.uid,
            "argv_hash": self.argv_hash,
            "launch_id": self.launch_id,
        }

    @classmethod
    def from_dict(cls, data: dict) -> ProcessIdentity:
        """Rebuild an identity from to_dict() output."""
        return cls(
            pid=int(data["pid"]),
            pgid=int(data["pgid"]),
            sid=int(data["sid"]),
            boot_id=str(data["boot_id"]),
            start_ticks=int(data["start_ticks"]),
            uid=int(data["uid"]),
            argv_hash=str(data["argv_hash"]),
            launch_id=str(data["launch_id"]),
        )


@dataclass(frozen=True)
class TaskProcessRecord:
    task_id: str
    argv: list[str]
    identity: ProcessIdentity
    is_callback: bool = False

    def to_dict(self) -> dict:
        """The record as a JSON-ready dict for process.json."""
        record: dict[str, object] = {
            "task_id": self.task_id,
            "argv": self.argv,
            "identity": self.identity.to_dict(),
        }
        if self.is_callback:
            record["is_callback"] = True
        return record

    @classmethod
    def from_dict(cls, data: dict) -> "TaskProcessRecord":
        """Rebuild a record from to_dict() output."""
        return cls(
            task_id=str(data["task_id"]),
            argv=[str(value) for value in data["argv"]],
            identity=ProcessIdentity.from_dict(data["identity"]),
            is_callback=bool(data.get("is_callback", False)),
        )


@dataclass(frozen=True)
class _ProcessSnapshot:
    state: str
    pgid: int
    sid: int
    start_ticks: int
    uid: int
    argv_hash: str


class _ProcessBackend(Protocol):
    def read_process(self, pid: int) -> _ProcessSnapshot:
        """The state, group, session, owner and start token of one process."""
        pass

    def read_boot_id(self) -> str:
        """A value that changes on every boot, so a stored identity from before a reboot is stale."""
        pass

    def has_environment_entry(self, pid: int, entry: str) -> bool:
        """Whether the process environment carries this KEY=value entry."""
        pass

    def argv_hash(self, argv: list[str]) -> str:
        """A hash of the command line, in the form this backend can read back from a live process."""
        pass

    def find_pids(self, entry: str, pgid: int | None = None) -> list[int]:
        """Every process that may carry this KEY=value entry or be in the group. The caller
        checks each one, so this may list too many but never too few."""
        pass

    def command_line(self, pid: int) -> str:
        """The process command line as one space-separated string."""
        pass

    def find_pids_by_command(self, markers: list[str]) -> list[int]:
        """Every process whose command line may hold every marker, for the caller to check."""
        pass


class _ProcSysBackend:
    """Reads process identity from /proc, as found on Linux."""

    boot_id_path = Path("/proc/sys/kernel/random/boot_id")
    proc_root = Path("/proc")

    def read_process(self, pid: int) -> _ProcessSnapshot:
        """The process snapshot, read from /proc/<pid>/stat and status."""
        process_dir = self.proc_root / str(pid)
        stat_text = (process_dir / "stat").read_text(encoding="utf-8")
        fields = stat_text[stat_text.rfind(")") + 2 :].split()
        if len(fields) < 20:
            raise ValueError(f"Invalid process stat for {pid}")
        return _ProcessSnapshot(
            state=fields[0],
            pgid=int(fields[2]),
            sid=int(fields[3]),
            start_ticks=int(fields[19]),
            uid=process_dir.stat().st_uid,
            argv_hash=hashlib.sha256((process_dir / "cmdline").read_bytes()).hexdigest(),
        )

    def read_boot_id(self) -> str:
        """The kernel boot id from /proc."""
        return self.boot_id_path.read_text(encoding="utf-8").strip()

    def has_environment_entry(self, pid: int, entry: str) -> bool:
        """Whether /proc/<pid>/environ holds this KEY=value entry."""
        environment = (self.proc_root / str(pid) / "environ").read_bytes().split(b"\0")
        return entry.encode() in environment

    def argv_hash(self, argv: list[str]) -> str:
        """SHA-256 of the NUL-separated command line, as /proc/<pid>/cmdline stores it."""
        command_line = b"\0".join(os.fsencode(argument) for argument in argv) + b"\0"
        return hashlib.sha256(command_line).hexdigest()

    def iter_pids(self) -> list[int]:
        """Every numeric entry in /proc."""
        try:
            entries = self.proc_root.iterdir()
        except OSError as error:
            raise OSError from error
        return [int(entry.name) for entry in entries if entry.name.isdigit()]

    def find_pids(self, entry: str, pgid: int | None = None) -> list[int]:
        """Every process, because reading one from /proc is cheap."""
        return self.iter_pids()

    def find_pids_by_command(self, markers: list[str]) -> list[int]:
        """Every process, because reading one from /proc is cheap."""
        return self.iter_pids()

    def command_line(self, pid: int) -> str:
        """/proc/<pid>/cmdline with NUL separators turned into spaces."""
        raw = (self.proc_root / str(pid) / "cmdline").read_bytes()
        return os.fsdecode(raw.replace(b"\0", b" "))


class _DarwinPsBackend:
    """Reads process identity via the standard macOS `ps`/`sysctl` tools.

    There is no /proc on macOS, so this shells out instead of reading kernel
    structures directly. Only single-token `ps` fields are combined into one
    call; `command` (which may contain spaces) is always fetched alone so its
    value is never ambiguous with neighboring fields.
    """

    def read_process(self, pid: int) -> _ProcessSnapshot:
        """The process snapshot, read with ps."""
        listing = self._run(["ps", "-p", str(pid), "-o", "pid=,ppid=,pgid=,stat=,uid=,start="])
        parts = listing.split()
        if len(parts) < 6:
            raise ProcessLookupError(pid)
        command = self._run(["ps", "-ww", "-p", str(pid), "-o", "command="])
        if not command:
            raise ProcessLookupError(pid)
        return _ProcessSnapshot(
            state=parts[3][0],
            pgid=int(parts[2]),
            sid=os.getsid(pid),
            start_ticks=self._token_id(parts[5]),
            uid=int(parts[4]),
            argv_hash=self._hash(self._drop_executable(command)),
        )

    def read_boot_id(self) -> str:
        """The kernel boot time from sysctl, which serves as the boot id on macOS."""
        return self._run(["sysctl", "-n", "kern.boottime"])

    def has_environment_entry(self, pid: int, entry: str) -> bool:
        """Whether `ps -E` shows this KEY=value entry in the process environment."""
        return entry in self._run(["ps", "-E", "-ww", "-p", str(pid), "-o", "command="])

    def argv_hash(self, argv: list[str]) -> str:
        """SHA-256 of the command line without the executable, as ps shows it."""
        return self._hash(self._drop_executable(" ".join(argv)))

    def find_pids(self, entry: str, pgid: int | None = None) -> list[int]:
        """The candidates from one ps listing, because a ps for each process takes many seconds."""
        listing = self._list_commands("-E")
        return [pid for pid, group, command in listing if group == pgid or entry in command]

    def find_pids_by_command(self, markers: list[str]) -> list[int]:
        """The candidates from one ps listing."""
        listing = self._list_commands()
        return [pid for pid, _, command in listing if all(marker in command for marker in markers)]

    def _list_commands(self, *options: str) -> list[tuple[int, int, str]]:
        """The pid, group and command of every process."""
        argv = ["ps", "-A", *options, "-ww", "-o", "pid=", "-o", "pgid=", "-o", "command="]
        try:
            listing = self._run(argv)
        except (subprocess.SubprocessError, OSError) as error:
            raise OSError(str(error)) from error
        rows = re.findall(r"^ *(\d+) +(\d+) (.*)$", listing, re.MULTILINE)
        return [(int(pid), int(group), command) for pid, group, command in rows]

    def command_line(self, pid: int) -> str:
        """The full command line that ps shows."""
        return self._run(["ps", "-ww", "-p", str(pid), "-o", "command="])

    @staticmethod
    def _drop_executable(command: str) -> str:
        """Strip the leading executable token.

        macOS framework Python builds re-exec themselves into a different
        binary path (e.g. venv's `bin/python` launches as
        `Python.app/Contents/MacOS/Python`), so comparing the interpreter
        path itself is unreliable. The remaining arguments are specific
        enough to detect drift, backed by the launch-id environment check.
        """
        return command.partition(" ")[2]

    @staticmethod
    def _hash(rendered: str) -> str:
        """SHA-256 hex digest of a string."""
        return hashlib.sha256(rendered.encode()).hexdigest()

    @staticmethod
    def _token_id(token: str) -> int:
        """A stable integer derived from a text token, such as a ps start time."""
        return int.from_bytes(hashlib.sha256(token.encode()).digest()[:8], "big")

    @staticmethod
    def _run(argv: list[str]) -> str:
        """Stdout of a ps or sysctl command run in the C locale. A command line need not be text."""
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            env={**os.environ, "LC_ALL": "C"},
        )
        if result.returncode != 0 or not result.stdout.strip():
            raise ProcessLookupError(" ".join(argv))
        return result.stdout.strip()


def _default_backend() -> _ProcessBackend:
    """The process backend for this platform: ps on macOS, /proc elsewhere."""
    return _DarwinPsBackend() if HostPlatform().is_macos else _ProcSysBackend()


class ProcessInspector:
    def __init__(self, backend: _ProcessBackend | None = None) -> None:
        self._backend = backend or _default_backend()
        # The proven processes of each launch id, which stay ours when they can no longer be read.
        self._proven: dict[str, dict[int, _ProcessSnapshot]] = {}

    def capture(
        self,
        pid: int,
        expected_argv: list[str],
        launch_id: str,
    ) -> ProcessIdentity:
        """The identity of a just-started task wrapper, retried until it has set up its process group."""
        deadline = time.monotonic() + 1.0
        while True:
            try:
                return self._capture_once(pid, expected_argv, launch_id)
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)

    def _capture_once(
        self,
        pid: int,
        expected_argv: list[str],
        launch_id: str,
    ) -> ProcessIdentity:
        """Read the identity once; raise RuntimeError while the wrapper is not yet a group leader."""
        snapshot = self._read_process(pid)
        if snapshot.state == "Z":
            raise ProcessLookupError(pid)
        if snapshot.pgid != pid or snapshot.sid != pid:
            raise RuntimeError(f"Task wrapper {pid} is not a process-group leader")
        if snapshot.argv_hash != self._argv_hash(expected_argv):
            raise RuntimeError(f"Task wrapper {pid} has unexpected arguments")
        if not self._has_launch_id(pid, launch_id):
            raise RuntimeError(f"Task wrapper {pid} has no launch identity")
        return ProcessIdentity(
            pid=pid,
            pgid=snapshot.pgid,
            sid=snapshot.sid,
            boot_id=self._read_boot_id(),
            start_ticks=snapshot.start_ticks,
            uid=snapshot.uid,
            argv_hash=snapshot.argv_hash,
            launch_id=launch_id,
        )

    def inspect(
        self,
        identity: ProcessIdentity,
        expected_argv: list[str],
    ) -> ProcessOwnership:
        """Whether the recorded process is still ours, gone, stale or unknown."""
        try:
            if identity.argv_hash != self._argv_hash(expected_argv):
                return ProcessOwnership.STALE
            if identity.boot_id != self._read_boot_id():
                return ProcessOwnership.STALE
            snapshot = self._read_process(identity.pid)
        except (FileNotFoundError, ProcessLookupError):
            return self._inspect_group(identity)
        except (PermissionError, OSError, ValueError):
            return ProcessOwnership.UNKNOWN

        if snapshot.state == "Z":
            return self._inspect_group(identity)
        if (
            snapshot.pgid != identity.pgid
            or snapshot.sid != identity.sid
            or snapshot.start_ticks != identity.start_ticks
            or snapshot.uid != identity.uid
            or snapshot.argv_hash != identity.argv_hash
        ):
            return ProcessOwnership.STALE
        try:
            return (
                ProcessOwnership.OWNED
                if self._has_launch_id(identity.pid, identity.launch_id)
                else ProcessOwnership.STALE
            )
        except (PermissionError, OSError):
            return ProcessOwnership.UNKNOWN

    def owned_pids(self, identity: ProcessIdentity) -> set[int]:
        """Every live process in the identity's group that carries its launch id."""
        if identity.boot_id != self._read_boot_id():
            return set()
        owned = set()
        for pid in self._find_pids(identity.launch_id):
            try:
                snapshot = self._read_process(pid)
                if (
                    snapshot.state != "Z"
                    and snapshot.uid == identity.uid
                    and self._has_launch_id(pid, identity.launch_id)
                ):
                    owned.add(pid)
            except (FileNotFoundError, ProcessLookupError, PermissionError, OSError, ValueError):
                continue
        return owned

    def get_callback_pids(self, pids: set[int]) -> set[int]:
        """The pids that run a task callback or were started by one."""
        callback_pids = set()
        for pid in pids:
            try:
                if self._backend.has_environment_entry(pid, CALLBACK_ENV_ENTRY):
                    callback_pids.add(pid)
            except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
                continue
        return callback_pids

    def get_pid_matching(self, markers: list[str], hint_pid: int | None = None) -> int | None:
        """Live pid whose command line contains every marker."""
        if hint_pid is not None and self._command_matches(hint_pid, markers):
            return hint_pid
        for pid in self._backend.find_pids_by_command(markers):
            if pid != hint_pid and self._command_matches(pid, markers):
                return pid
        return None

    def _command_matches(self, pid: int, markers: list[str]) -> bool:
        """Whether the process command line holds every marker; False when it cannot be read."""
        try:
            command = self._backend.command_line(pid)
        except (FileNotFoundError, ProcessLookupError, PermissionError, OSError, ValueError):
            return False
        return all(marker in command for marker in markers)

    def inspect_members(self, identity: ProcessIdentity) -> dict[int, ProcessOwnership]:
        """The task's processes as OWNED, and as UNKNOWN those that may be. Raise OSError when they cannot
        be listed. Outside the group, only the launch id makes a process ours."""
        proven = self._proven.get(identity.launch_id, {})
        pids = {identity.pid, *proven, *self._find_pids(identity.launch_id, identity.pgid)}
        snapshots = {pid: self._process_snapshot(pid)[0] for pid in pids}
        states = {pid: self._inspect_member(identity, pid, snapshots[pid], proven.get(pid)) for pid in pids}
        owned = {
            pid: snapshot for pid, snapshot in snapshots.items() if states[pid] == ProcessOwnership.OWNED
        }
        # A group id is not reused while the group has a member, so one with the launch id proves the
        # others. A program can clear its environment, and macOS hides that of its own programs.
        is_group_ours = any(snapshot and snapshot.pgid == identity.pgid for snapshot in owned.values())
        members: dict[int, ProcessOwnership] = {}
        for pid, state in states.items():
            if state == ProcessOwnership.STALE and is_group_ours:
                state = ProcessOwnership.OWNED
            if state != ProcessOwnership.DEAD:
                members[pid] = ProcessOwnership.UNKNOWN if state == ProcessOwnership.STALE else state
        self._remember(identity, members, snapshots)
        return members

    def _inspect_member(
        self,
        identity: ProcessIdentity,
        pid: int,
        snapshot: _ProcessSnapshot | None,
        proven: _ProcessSnapshot | None,
    ) -> ProcessOwnership:
        """OWNED with the launch id or when proven before, STALE for a process of the group without it,
        UNKNOWN when it cannot be read, and DEAD when it has ended or is not the task's."""
        if snapshot is None:
            is_member = self._is_in_group(pid, identity) or (proven is not None and self._is_alive(pid))
            return ProcessOwnership.UNKNOWN if is_member else ProcessOwnership.DEAD
        if snapshot.state == "Z" or snapshot.uid != identity.uid:
            return ProcessOwnership.DEAD
        has_launch_id, is_unreadable = self._snapshot_launch_id(pid, snapshot, identity)
        if has_launch_id or (proven is not None and proven.start_ticks == snapshot.start_ticks):
            return ProcessOwnership.OWNED
        if not self._is_in_group(pid, identity):
            return ProcessOwnership.DEAD
        return ProcessOwnership.UNKNOWN if is_unreadable else ProcessOwnership.STALE

    def _remember(
        self,
        identity: ProcessIdentity,
        members: dict[int, ProcessOwnership],
        snapshots: dict[int, _ProcessSnapshot | None],
    ) -> None:
        """Keep the proven members until they end."""
        proven = self._proven.pop(identity.launch_id, {})
        for pid in proven.keys() - members.keys():
            del proven[pid]
        for pid, state in members.items():
            snapshot = snapshots[pid]
            if state == ProcessOwnership.OWNED and snapshot is not None:
                proven[pid] = snapshot
        if proven:
            self._proven[identity.launch_id] = proven

    @staticmethod
    def _is_in_group(pid: int, identity: ProcessIdentity) -> bool:
        """Whether the process is in the task's group, also when nothing else can be read."""
        try:
            return os.getpgid(pid) == identity.pgid
        except OSError:
            return False

    @staticmethod
    def _is_alive(pid: int) -> bool:
        """Whether the pid exists."""
        try:
            os.getpgid(pid)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True

    def is_leader_dead(self, identity: ProcessIdentity) -> bool:
        """Whether the group leader has exited or become a zombie."""
        try:
            snapshot = self._read_process(identity.pid)
        except (FileNotFoundError, ProcessLookupError):
            return True
        except (PermissionError, OSError, ValueError):
            return False
        return snapshot.state == "Z" or snapshot.start_ticks != identity.start_ticks

    def _inspect_group(self, identity: ProcessIdentity) -> ProcessOwnership:
        """The ownership of the process group as a whole."""
        try:
            pids = self._find_pids(identity.launch_id, identity.pgid)
        except OSError:
            return ProcessOwnership.UNKNOWN

        states = self._inspect_group_states(pids, identity)
        if ProcessOwnership.OWNED in states:
            return ProcessOwnership.OWNED
        if ProcessOwnership.UNKNOWN in states:
            return ProcessOwnership.UNKNOWN
        return ProcessOwnership.STALE if ProcessOwnership.STALE in states else ProcessOwnership.DEAD

    def _inspect_group_states(
        self,
        pids: list[int],
        identity: ProcessIdentity,
    ) -> list[ProcessOwnership]:
        """The ownership of each live member of the group."""
        states = []
        for pid in pids:
            state = self._inspect_group_entry(pid, identity)
            if state is not None:
                states.append(state)
        return states

    def _inspect_group_entry(self, pid: int, identity: ProcessIdentity) -> ProcessOwnership | None:
        """The ownership of one process in the group, or None when it does not count."""
        snapshot, failed_unknown = self._process_snapshot(pid)
        if snapshot is None:
            return ProcessOwnership.UNKNOWN if failed_unknown else None
        if snapshot.state == "Z":
            return None

        has_launch_id, launch_unknown = self._snapshot_launch_id(pid, snapshot, identity)
        if has_launch_id:
            return ProcessOwnership.OWNED
        if snapshot.pgid != identity.pgid:
            return None
        # Without the launch id it may still be the task's: see inspect_members.
        is_same_user = snapshot.uid == identity.uid
        return ProcessOwnership.UNKNOWN if launch_unknown or is_same_user else ProcessOwnership.STALE

    def _process_snapshot(self, pid: int) -> tuple[_ProcessSnapshot | None, bool]:
        """The process snapshot, and whether a failed read means the state is unknown."""
        try:
            return self._read_process(pid), False
        except (FileNotFoundError, ProcessLookupError):
            return None, False
        except (PermissionError, OSError, ValueError):
            return None, True

    def _snapshot_launch_id(
        self,
        pid: int,
        snapshot: _ProcessSnapshot,
        identity: ProcessIdentity,
    ) -> tuple[bool, bool]:
        """Whether the process carries the launch id, and whether the answer is unknown."""
        if snapshot.uid != identity.uid:
            return False, False
        try:
            return self._has_launch_id(pid, identity.launch_id), False
        except (PermissionError, OSError):
            return False, True

    def _read_process(self, pid: int) -> _ProcessSnapshot:
        """The backend's snapshot of one process."""
        return self._backend.read_process(pid)

    def _read_boot_id(self) -> str:
        """The backend's boot id."""
        return self._backend.read_boot_id()

    def _has_launch_id(self, pid: int, launch_id: str) -> bool:
        """Whether the backend sees this launch id in the process."""
        return self._backend.has_environment_entry(pid, f"{_LAUNCH_ID_ENV}={launch_id}")

    def _argv_hash(self, argv: list[str]) -> str:
        """The backend's hash of a command line."""
        return self._backend.argv_hash(argv)

    def _find_pids(self, launch_id: str, pgid: int | None = None) -> list[int]:
        """Every process that may carry this launch id or be in the group."""
        return self._backend.find_pids(f"{_LAUNCH_ID_ENV}={launch_id}", pgid)
