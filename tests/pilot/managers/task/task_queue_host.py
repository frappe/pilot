from __future__ import annotations

import signal
import sys
from dataclasses import dataclass
from pathlib import Path

from pilot.internal.tasks.callbacks import BoundedCallback
from pilot.internal.tasks.models import TaskStatus
from pilot.internal.tasks.process import TaskProcess
from pilot.internal.tasks.process_identity import ProcessIdentity, ProcessOwnership, TaskProcessRecord

TASKS = ("20260715-120000-aaaaaa", "20260715-120000-bbbbbb")
TRIGGERS = {
    TaskStatus.SUCCESS: "on_success",
    TaskStatus.FAILED: "on_failure",
    TaskStatus.KILLED: "on_cancel",
}
CALLBACKS = {
    trigger: {"operation": "reload-workers", "args": {"trigger": trigger}} for trigger in TRIGGERS.values()
}
LIVE_WRAPPER = {"waiting", "live", "callback"}
WRAPPER_STEPS = {
    "wrapper_reads_status": "can_read_status",
    "command_exits": "is_command_running",
    "finalize_task": "can_finalize",
    "callback_handler": "can_run_callback",
    "remove_callbacks": "can_remove_callbacks",
    "wrapper_crash": "can_crash",
}


@dataclass
class Group:
    """One task's fake process group: the wrapper, its command and its callback child."""

    index: int
    wrapper: str = "none"
    command: str = "none"
    ready: str = "pending"
    cancel_requested: bool = False
    callback: dict | None = None
    callback_ran: bool = False

    @property
    def wrapper_pid(self) -> int:
        return 1000 + self.index

    @property
    def command_pid(self) -> int:
        return 2000 + self.index

    @property
    def callback_pid(self) -> int:
        return 3000 + self.index

    @property
    def live_pids(self) -> set[int]:
        pids = set()
        if self.wrapper in LIVE_WRAPPER:
            pids.add(self.wrapper_pid)
        if self.command == "running":
            pids.add(self.command_pid)
        if self.wrapper == "callback" and self.callback and not self.callback_ran:
            pids.add(self.callback_pid)
        return pids

    @property
    def is_alive(self) -> bool:
        return bool(self.live_pids)

    @property
    def is_command_running(self) -> bool:
        return self.command == "running"

    @property
    def can_read_status(self) -> bool:
        return self.wrapper == "waiting" and self.ready != "pending"

    @property
    def can_finalize(self) -> bool:
        return self.wrapper == "live" and not self.is_command_running

    @property
    def can_run_callback(self) -> bool:
        return self.wrapper == "callback" and bool(self.callback) and not self.callback_ran

    @property
    def can_remove_callbacks(self) -> bool:
        return self.wrapper == "callback" and not self.can_run_callback

    @property
    def can_crash(self) -> bool:
        return self.wrapper in {"live", "callback"} and not self.is_command_running

    def record(self, task: str) -> TaskProcessRecord:
        identity = ProcessIdentity(
            pid=self.wrapper_pid,
            pgid=self.wrapper_pid,
            sid=self.wrapper_pid,
            boot_id="boot",
            start_ticks=1,
            uid=0,
            argv_hash="argv",
            launch_id=task,
        )
        return TaskProcessRecord(task, ["wrapper", task], identity)


class FakeHost:
    """Stands in for /proc and signals; every other call is the real code. `blind` makes /proc reads fail."""

    def __init__(self) -> None:
        self.groups: dict[str, Group] = {}
        self.blind = False
        self.on_term = None
        self.on_command_kill = None
        self.callback_runs: dict[str, list[str]] = {}

    def make_process(self, root: Path) -> TaskProcess:
        process = TaskProcess(root)
        process._inspector = self
        process._open_pid_descriptor = lambda pid: None
        process._send_signal = lambda pid, descriptor, signum: self.send_signal(pid, signum)
        return process

    def spawn(self, task: str) -> None:
        self.groups[task] = Group(TASKS.index(task), wrapper="waiting")

    def kill_group(self, task: str) -> None:
        if group := self.groups.get(task):
            group.wrapper = "dead" if group.wrapper in LIVE_WRAPPER else group.wrapper
            group.command = "fail" if group.command == "running" else group.command

    def close_pending_pipes(self) -> None:
        for group in self.groups.values():
            if group.ready == "pending":
                group.ready = "closed"

    def send_signal(self, pid: int, signum: int) -> bool:
        group = next((group for group in self.groups.values() if pid in group.live_pids), None)
        if group is None:
            return False
        if pid == group.command_pid:
            group.command = "fail"
            if signum == signal.SIGKILL and self.on_command_kill:
                self.on_command_kill()
        elif pid == group.wrapper_pid and signum == signal.SIGTERM:
            group.cancel_requested = True
            if self.on_term:
                group.command = "fail" if group.command == "running" else group.command
                self.on_term()
        elif pid == group.wrapper_pid:
            group.wrapper = "dead"
        return True

    def record_callback(self, callback: BoundedCallback) -> None:
        task = callback.meta["task_id"]
        self.callback_runs.setdefault(task, []).append(callback.spec["args"]["trigger"])

    def inspect(self, identity: ProcessIdentity, argv: list[str]) -> ProcessOwnership:
        if self.blind:
            return ProcessOwnership.UNKNOWN
        group = self.groups.get(identity.launch_id)
        return ProcessOwnership.OWNED if group and group.is_alive else ProcessOwnership.DEAD

    def owned_pids(self, identity: ProcessIdentity) -> set[int]:
        if self.blind:
            return set()
        group = self.groups.get(identity.launch_id)
        return group.live_pids if group else set()

    def is_leader_dead(self, identity: ProcessIdentity) -> bool:
        return self.groups[identity.launch_id].wrapper not in LIVE_WRAPPER

    def get_callback_pids(self, pids: set[int]) -> set[int]:
        return {pid for pid in pids if pid >= 3000}

    def has_pid(self, identity: ProcessIdentity, pid: int) -> bool:
        return pid in self.owned_pids(identity)

    def inspect_pid(self, identity: ProcessIdentity, pid: int) -> ProcessOwnership:
        if self.blind:
            return ProcessOwnership.UNKNOWN
        return ProcessOwnership.OWNED if self.has_pid(identity, pid) else ProcessOwnership.DEAD

    def get_pid_matching(self, needles: list[str], hint: int | None) -> int | None:
        if self.blind:
            raise OSError("cannot list /proc")
        return None


def task_metadata(root: Path, task: str) -> dict:
    return {
        "task_id": task,
        "command": "build",
        "args": {},
        "command_argv": [sys.executable, "-c", "pass"],
        "queued_at": "2026-07-15T12:00:00+00:00",
        "started_at": None,
        "finished_at": None,
        "exit_code": None,
        "failure": None,
        "timeout_seconds": 3600,
        "bench_root": str(root),
    }
