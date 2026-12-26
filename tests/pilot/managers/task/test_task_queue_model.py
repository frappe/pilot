from __future__ import annotations

import contextlib
import json
import tempfile
import time
from pathlib import Path
from unittest import mock

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, precondition, rule

import pilot.internal.tasks.process as process_module
import pilot.internal.tasks.wrapper as wrapper
from pilot.exceptions import TaskConflictError, TaskNotCancellableError, TaskNotRunningError
from pilot.internal.tasks.callbacks import BoundedCallback
from pilot.internal.tasks.models import TERMINAL_TASK_STATUSES, TaskStatus
from pilot.internal.tasks.runner import TaskRunner
from pilot.internal.tasks.store import TaskStore
from pilot.internal.tasks.worker import TaskWorker
from pilot.internal.tasks.worker_state import WorkerIntent, WorkerStore
from tests.pilot.managers.task.task_queue_host import (
    CALLBACKS,
    TASKS,
    TRIGGERS,
    WRAPPER_STEPS,
    FakeHost,
    Group,
    task_metadata,
)

ALLOWED = {
    (None, TaskStatus.QUEUED),
    (TaskStatus.QUEUED, TaskStatus.RUNNING),
    (TaskStatus.QUEUED, TaskStatus.KILLED),
    (TaskStatus.RUNNING, TaskStatus.SUCCESS),
    (TaskStatus.RUNNING, TaskStatus.FAILED),
    (TaskStatus.RUNNING, TaskStatus.KILLED),
}
MAX_CRASHES = 1
MAX_ENVIRONMENT_EVENTS = 1
UNKNOWN_GRACE_SECONDS = 60.0


class TaskQueueMachine(RuleBasedStateMachine):
    """Drives the real task store, queue, process control and wrapper steps against pilot/internal/tasks/spec/TaskQueue.tla."""

    @initialize(shared=st.booleans(), has_live_command=st.booleans())
    def start(self, shared: bool, has_live_command: bool = False) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.store = TaskStore(self.root)
        self.intents = WorkerStore(self.root)
        self.task_worker = TaskWorker(self.root)
        self.host = FakeHost()
        self.patches = [
            mock.patch.object(BoundedCallback, "run", lambda callback: self.host.record_callback(callback)),
            mock.patch("pilot.core.notification.events.task_failed", lambda *args: None),
            mock.patch.object(process_module, "CANCEL_GRACE_SECONDS", 0.05),
        ]
        for patch in self.patches:
            patch.start()
        self.shared = shared
        self.submitted: set[str] = set()
        self.previous: dict[str, TaskStatus | None] = dict.fromkeys(TASKS)
        self.worker = self.host.make_process(self.root)
        self.worker_step = "reconcile"
        self.queue_is_clear = False
        self.current: str | None = None
        self.wrapper_crashes = 0
        self.worker_crashes = 0
        self.has_callbacks: dict[str, bool] = {}
        self.must_end_killed: set[str] = set()
        self.stops = 0
        self.drains = 0
        self.blinds = 0
        if has_live_command:
            self.run_first_command()

    def run_first_command(self) -> None:
        """Random steps seldom get as far as a live command, so half the runs start with one."""
        self.create_queued(TASKS[0])
        while self.worker_step != "waiting":
            self.status_moves_forward()
            self.step_worker()
        self.wrapper_reads_status(TASKS[0])

    def teardown(self) -> None:
        if not hasattr(self, "directory"):
            return
        try:
            self.settle()
            self.check_settled()
        finally:
            for patch in self.patches:
                patch.stop()
            self.directory.cleanup()

    # ---- submitter ----

    @precondition(lambda self: len(self.submitted) < len(TASKS))
    @rule(data=st.data())
    def submit(self, data: st.DataObject) -> None:
        task = data.draw(st.sampled_from([task for task in TASKS if task not in self.submitted]))
        self.create_queued(task, data.draw(st.booleans(), label="has_callbacks"))

    def create_queued(self, task: str, has_callbacks: bool = True) -> None:
        if task in self.submitted:
            return
        self.submitted.add(task)
        self.has_callbacks[task] = has_callbacks
        private_files = {"secrets.json": json.dumps({"password": "secret"})}
        if has_callbacks:
            private_files["callbacks.json"] = json.dumps(CALLBACKS)
        with contextlib.suppress(TaskConflictError):
            self.store.create_queued(
                task_metadata(self.root, task),
                private_files,
                resource_key="site:shared" if self.shared else f"site:{task}",
            )

    # ---- worker ----

    @precondition(lambda self: self.worker_step == "reconcile")
    @rule()
    def reconcile(self) -> None:
        self.queue_is_clear = self.worker.reconcile() is None

    @precondition(lambda self: self.worker_step == "reconcile" and self.queue_is_clear)
    @rule()
    def claim_next(self) -> None:
        may_claim = (
            self.intents.read_intent() == WorkerIntent.RUNNING and not self.task_worker._drain.is_set()
        )
        self.current = self.task_worker._claim_next()
        assert may_claim or self.current is None, "NoClaimWhileStopped"
        self.queue_is_clear = False
        if self.current is not None:
            self.worker_step = "claimed"

    @precondition(lambda self: self.worker_step == "claimed")
    @rule()
    def start_process(self) -> None:
        self.host.spawn(self.current)
        self.worker_step = "spawned"

    @precondition(lambda self: self.worker_step in {"claimed", "spawned"})
    @rule()
    def abort_start(self) -> None:
        self.worker._abort_start(self.current, None)
        self.host.kill_group(self.current)
        self.worker_step = "reconcile"

    @precondition(lambda self: self.worker_step == "spawned")
    @rule()
    def write_process(self) -> None:
        group = self.host.groups[self.current]
        self.store.write_process(self.current, group.wrapper_pid, group.record(self.current).to_dict())
        self.worker_step = "recorded"

    @precondition(lambda self: self.worker_step == "recorded")
    @rule()
    def signal_ready(self) -> None:
        group = self.host.groups[self.current]
        if group.wrapper == "waiting":
            group.ready = "ok"
            self.worker_step = "waiting"
            return
        self.worker._abort_start(self.current, None)
        self.worker_step = "reconcile"

    @precondition(lambda self: self.worker_step == "waiting" and not self.host.groups[self.current].is_alive)
    @rule()
    def wait_for_task(self) -> None:
        self.worker.interrupt(self.current)
        self.worker_step = "reconcile"

    @precondition(lambda self: self.worker_step in {"waiting", "reconcile"} and self.recorded_running_task)
    @rule(wrapper_reacts=st.booleans())
    def enforce_timeout(self, wrapper_reacts: bool) -> None:
        """The time limit ends; a wrapper that sees its command die may finalize the task at once."""
        task = self.recorded_running_task
        ends_now = not self.host.blind and self.host.groups[task].is_alive
        self.store.update_metadata(task, {"timeout_seconds": 0})
        self.worker._deadlines.pop(task, None)
        self.host.on_command_kill = (lambda: self.finalize_task(task)) if wrapper_reacts else None
        self.worker.enforce_timeout(task)
        self.host.on_command_kill = None
        if ends_now:
            failure = self.store.read_metadata(task)["failure"]
            assert failure == {"code": "task_timeout"}, "TimeoutEndsTheTask"

    @property
    def recorded_running_task(self) -> str | None:
        """The running task with a process record, also one that an earlier worker started."""
        for task in TASKS:
            if self.status(task) == TaskStatus.RUNNING and self.store.read_process(task) is not None:
                return task
        return None

    @precondition(lambda self: self.worker_crashes < MAX_CRASHES)
    @rule()
    def worker_crash(self) -> None:
        self.worker_crashes += 1
        self.host.close_pending_pipes()
        self.restart_worker()

    def restart_worker(self) -> None:
        """A new worker with no memory: deadlines, UNKNOWN clocks and drain start fresh."""
        self.worker = self.host.make_process(self.root)
        self.task_worker = TaskWorker(self.root)
        self.worker_step = "reconcile"
        self.queue_is_clear = False

    # ---- environment ----

    @precondition(lambda self: self.stops < MAX_ENVIRONMENT_EVENTS)
    @rule()
    def stop_worker(self) -> None:
        self.stops += 1
        self.intents.write_intent(WorkerIntent.STOPPED)

    @rule()
    def resume_worker(self) -> None:
        self.intents.write_intent(WorkerIntent.RUNNING)

    @precondition(lambda self: self.drains < MAX_ENVIRONMENT_EVENTS)
    @rule()
    def drain(self) -> None:
        self.drains += 1
        self.task_worker.request_drain()

    @precondition(lambda self: self.task_worker._drain.is_set() and self.worker_step == "reconcile")
    @rule()
    def restart_after_drain(self) -> None:
        self.restart_worker()

    @precondition(lambda self: self.blinds < MAX_ENVIRONMENT_EVENTS and not self.host.blind)
    @rule()
    def proc_goes_blind(self) -> None:
        self.blinds += 1
        self.host.blind = True

    @precondition(lambda self: self.host.blind)
    @rule()
    def proc_recovers(self) -> None:
        self.host.blind = False

    @precondition(lambda self: bool(self.worker._unknown_since))
    @rule()
    def unknown_grace_expires(self) -> None:
        expired = time.monotonic() - UNKNOWN_GRACE_SECONDS - 1
        self.worker._unknown_since = dict.fromkeys(self.worker._unknown_since, expired)

    # ---- wrapper and command ----

    @precondition(lambda self: bool(self.wrapper_moves))
    @rule(data=st.data())
    def wrapper_moves_one_step(self, data: st.DataObject) -> None:
        step, task = data.draw(st.sampled_from(self.wrapper_moves))
        if step == "command_exits":
            self.command_exits(task, data.draw(st.booleans(), label="succeeded"))
        else:
            getattr(self, step)(task)

    @property
    def wrapper_moves(self) -> list[tuple[str, str]]:
        """The wrapper and command steps that can run now, as (method, task) pairs."""
        return [
            (step, task)
            for task, group in self.host.groups.items()
            for step, guard in WRAPPER_STEPS.items()
            if getattr(group, guard)
        ]

    def wrapper_reads_status(self, task: str) -> None:
        group = self.host.groups.get(task)
        if group is None or not group.can_read_status:
            return
        if group.ready == "closed" or self.store.read_status(task) != TaskStatus.RUNNING:
            group.wrapper = "exited"
            return
        group.wrapper = "live"
        group.command = "running"

    def command_exits(self, task: str, succeeded: bool) -> None:
        group = self.host.groups.get(task)
        if group is not None and group.command == "running":
            group.command = "ok" if succeeded else "fail"

    def finalize_task(self, task: str) -> None:
        group = self.host.groups.get(task)
        if group is None or not group.can_finalize:
            return
        self.store.remove_private_files(task, "secrets.json")
        wrapper._cancel_requested = group.cancel_requested
        status = wrapper._finalize_task(self.store, task, 0 if group.command == "ok" else 1)
        group.callback = CALLBACKS[TRIGGERS[status]] if self.has_callbacks[task] else None
        group.wrapper = "callback"

    def callback_handler(self, task: str) -> None:
        group = self.host.groups.get(task)
        if group is None or not group.can_run_callback:
            return
        wrapper.callback_handler(
            group.callback, self.store.task_dir(task) / "output.log", self.store.read_metadata(task)
        )
        group.callback_ran = True

    def remove_callbacks(self, task: str) -> None:
        group = self.host.groups.get(task)
        if group is None or not group.can_remove_callbacks:
            return
        self.store.remove_private_files(task, "callbacks.json", "on_success.bin", "on_failure.bin")
        group.wrapper = "exited"

    def wrapper_crash(self, task: str) -> None:
        group = self.host.groups.get(task)
        if group is None or not group.can_crash or self.wrapper_crashes >= MAX_CRASHES:
            return
        group.wrapper = "dead"
        self.wrapper_crashes += 1

    # ---- Admin API ----

    @precondition(lambda self: any(status and status.is_active for status in map(self.status, TASKS)))
    @rule(data=st.data())
    def kill_active_task(self, data: st.DataObject) -> None:
        active = [task for task in TASKS if (status := self.status(task)) and status.is_active]
        self.kill(
            data.draw(st.sampled_from(active)), data.draw(st.booleans(), label="wrapper_finishes_on_term")
        )

    def kill(self, task: str, wrapper_finishes_on_term: bool) -> None:
        """Admin kill; the wrapper may finish between SIGTERM and _mark_killed."""
        is_live_run = (
            self.status(task) == TaskStatus.RUNNING and self.host.groups.get(task, Group(0)).is_alive
        )
        runner = TaskRunner(self.root, {}, {})
        runner._processes = self.host.make_process(self.root)
        self.host.on_term = (lambda: self.finalize_task(task)) if wrapper_finishes_on_term else None
        try:
            runner.kill(task)
        except (TaskNotRunningError, TaskNotCancellableError):
            return
        finally:
            self.host.on_term = None
        if is_live_run:
            self.must_end_killed.add(task)

    # ---- invariants ----

    @invariant()
    def status_moves_forward(self) -> None:
        if not hasattr(self, "store"):
            return
        for task in TASKS:
            status = self.status(task)
            if status != self.previous[task]:
                assert (self.previous[task], status) in ALLOWED
            self.previous[task] = status

    @invariant()
    def one_running_task(self) -> None:
        if hasattr(self, "store"):
            assert sum(self.status(task) == TaskStatus.RUNNING for task in TASKS) <= 1

    @invariant()
    def one_live_command(self) -> None:
        if hasattr(self, "host"):
            assert sum(group.command == "running" for group in self.host.groups.values()) <= 1

    @invariant()
    def resource_exclusive(self) -> None:
        if hasattr(self, "store") and self.shared:
            assert sum(self.is_holding(task) for task in TASKS) <= 1

    @invariant()
    def live_group_holds_resources(self) -> None:
        if hasattr(self, "host"):
            for task, group in self.host.groups.items():
                assert not group.is_alive or group.ready == "closed" or self.is_holding(task)

    @invariant()
    def command_only_after_claim(self) -> None:
        if hasattr(self, "host"):
            for task, group in self.host.groups.items():
                if group.command != "none":
                    assert (
                        self.status(task) == TaskStatus.RUNNING or self.status(task) in TERMINAL_TASK_STATUSES
                    )

    @invariant()
    def callback_matches_status(self) -> None:
        if hasattr(self, "host"):
            for task, triggers in self.host.callback_runs.items():
                assert all(trigger == TRIGGERS.get(self.status(task)) for trigger in triggers)

    @invariant()
    def accepted_kill_ends_killed(self) -> None:
        if hasattr(self, "store"):
            assert all(self.status(task) == TaskStatus.KILLED for task in self.must_end_killed)

    @invariant()
    def callback_at_most_once(self) -> None:
        if hasattr(self, "host") and self.wrapper_crashes == 0:
            assert all(len(triggers) <= 1 for triggers in self.host.callback_runs.values())

    # ---- liveness ----

    def settle(self) -> None:
        """Run the fair processes until nothing changes, as weak fairness would."""
        self.host.blind = False
        self.resume_worker()
        for _ in range(40):
            before = self.snapshot()
            # A drain during a task takes effect only once the task ended.
            if self.task_worker._drain.is_set() and self.worker_step == "reconcile":
                self.restart_worker()
            for task in TASKS:
                self.create_queued(task)
                self.wrapper_reads_status(task)
                self.command_exits(task, True)
                self.finalize_task(task)
                self.callback_handler(task)
                self.remove_callbacks(task)
            self.step_worker()
            if self.snapshot() == before:
                return

    def step_worker(self) -> None:
        if self.worker_step == "reconcile":
            self.reconcile()
            if self.queue_is_clear:
                self.claim_next()
        elif self.worker_step == "claimed":
            self.start_process()
        elif self.worker_step == "spawned":
            self.write_process()
        elif self.worker_step == "recorded":
            self.signal_ready()
        elif not self.host.groups[self.current].is_alive:
            self.wait_for_task()

    def check_settled(self) -> None:
        for task in TASKS:
            status = self.status(task)
            task_dir = self.store.task_dir(task)
            assert status is None or status in TERMINAL_TASK_STATUSES, (task, status)
            assert not self.host.groups.get(task, Group(0)).is_alive
            if status is None:
                continue
            assert not (task_dir / "process.json").exists()
            assert not (task_dir / "callbacks.json").exists()
            assert not (task_dir / "secrets.json").exists()
            assert bool(self.host.callback_runs.get(task)) == self.has_callbacks[task], task

    def snapshot(self) -> tuple:
        return (
            tuple(self.status(task) for task in TASKS),
            tuple(self.is_holding(task) for task in TASKS),
            tuple((group.wrapper, group.command, group.ready) for group in self.host.groups.values()),
            self.worker_step,
        )

    # ---- to_model ----

    def status(self, task: str) -> TaskStatus | None:
        """Model `status`; None stands for "none" and "rejected"."""
        if not self.store.task_dir(task).exists():
            return None
        return self.store.read_status(task)

    def is_holding(self, task: str) -> bool:
        """Model `Holding`: active status, process.json or callbacks.json."""
        task_dir = self.store.task_dir(task)
        if not task_dir.exists():
            return False
        return (
            self.store.read_status(task).is_active
            or (task_dir / "process.json").exists()
            or (task_dir / "callbacks.json").exists()
        )


TestTaskQueueModel = TaskQueueMachine.TestCase
TestTaskQueueModel.settings = settings(
    max_examples=200,
    stateful_step_count=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
