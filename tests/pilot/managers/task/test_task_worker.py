from __future__ import annotations

import signal
import subprocess
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

import pilot.internal.tasks.worker as worker_module
from pilot.internal.tasks.store import TaskStore
from pilot.internal.tasks.worker import TaskWorker, WorkerRegistry
from pilot.internal.tasks.worker_state import WorkerIntent, WorkerStatus, WorkerStore
from pilot.managers.task.models import TaskStatus
from tests.pilot.commands.test_commands import make_bench


def test_setup_does_not_wait_for_the_database_it_has_not_created(tmp_path):
    bench = make_bench(tmp_path)
    bench.config.production.enabled = True
    with (
        patch("pilot.core.bench.Bench", return_value=bench),
        patch("pilot.core.bench.runtime.BenchRuntime") as runtime,
    ):
        TaskWorker(tmp_path)._wait_for_database()
    runtime.assert_not_called()


def enqueue(store: TaskStore, task_id: str, sequence: int) -> None:
    store.create_queued(
        {
            "task_id": task_id,
            "command": "build",
            "args": {},
            "command_argv": ["bench", "build"],
            "queue_sequence": sequence,
            "queued_at": "2026-07-15T12:00:00+00:00",
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
        }
    )


def test_worker_thread_runs_fifo_tasks_one_at_a_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = TaskStore(tmp_path)
    first = "20260715-120000-111111"
    second = "20260715-120000-222222"
    enqueue(store, first, 1)
    enqueue(store, second, 2)
    events: list[tuple[str, str]] = []
    completed = threading.Event()

    class Process:
        def __init__(self, task_id: str, pid: int) -> None:
            self.task_id = task_id
            self.pid = pid

        def wait(self, timeout: float | None = None) -> int:
            events.append(("wait", self.task_id))
            store.transition(self.task_id, TaskStatus.RUNNING, TaskStatus.SUCCESS)
            if self.task_id == second:
                completed.set()
            return 0

    def start_process(self, task_id: str):
        if task_id == second:
            assert events == [("start", first), ("wait", first)]
        events.append(("start", task_id))
        return Process(task_id, 4000 + len(events))

    monkeypatch.setattr(worker_module.TaskProcess, "start", start_process)
    worker = TaskWorker(tmp_path)

    worker.start()
    assert completed.wait(2)
    worker.request_drain()
    worker.join(2)

    assert not worker.is_alive()
    assert events == [
        ("start", first),
        ("wait", first),
        ("start", second),
        ("wait", second),
    ]
    assert store.read_status(first) == TaskStatus.SUCCESS
    assert store.read_status(second) == TaskStatus.SUCCESS
    assert WorkerStore(tmp_path).read_pid() is None
    assert WorkerStore(tmp_path).read_state().status == WorkerStatus.STOPPED


def test_worker_delegates_claimed_task_to_task_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = TaskStore(tmp_path)
    task_id = "20260715-120000-111111"
    enqueue(store, task_id, 1)
    completed = threading.Event()
    captured = []

    class Process:
        pid = 4321

        def wait(self, timeout: float | None = None) -> int:
            store.transition(task_id, TaskStatus.RUNNING, TaskStatus.SUCCESS)
            completed.set()
            return 0

    def start_process(self, requested_task_id: str):
        captured.append(requested_task_id)
        return Process()

    monkeypatch.setattr(worker_module.TaskProcess, "start", start_process)
    worker = TaskWorker(tmp_path)

    worker.start()
    assert completed.wait(2)
    worker.request_drain()
    worker.join(2)

    assert captured == [task_id]


def test_second_worker_thread_cannot_claim_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_id = "20260715-120000-111111"
    enqueue(TaskStore(tmp_path), task_id, 1)
    lock = WorkerStore(tmp_path).try_acquire()
    assert lock is not None
    monkeypatch.setattr(
        worker_module.TaskProcess,
        "start",
        lambda self, task_id: pytest.fail("task process was started"),
    )
    worker = TaskWorker(tmp_path)

    try:
        worker.start()
        worker.join(2)
    finally:
        lock.release()

    assert not worker.is_alive()
    assert TaskStore(tmp_path).read_status(task_id) == TaskStatus.QUEUED


def test_idle_drain_does_not_claim_new_work(tmp_path: Path) -> None:
    worker = TaskWorker(tmp_path)
    state = WorkerStore(tmp_path)
    worker.start()
    wait_for_status(state, WorkerStatus.IDLE)

    worker.request_drain()
    enqueue(TaskStore(tmp_path), "20260715-120000-111111", 1)
    worker.wake()
    worker.join(2)

    assert not worker.is_alive()
    assert TaskStore(tmp_path).read_status("20260715-120000-111111") == TaskStatus.QUEUED


def test_running_drain_finishes_current_task_and_leaves_next_queued(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = TaskStore(tmp_path)
    current = "20260715-120000-111111"
    queued = "20260715-120000-222222"
    enqueue(store, current, 1)
    started = threading.Event()
    finish = threading.Event()

    class Process:
        pid = 4321

        def wait(self, timeout: float | None = None) -> int:
            started.set()
            if not finish.wait(timeout):
                raise subprocess.TimeoutExpired("wrapper", timeout)
            store.transition(current, TaskStatus.RUNNING, TaskStatus.SUCCESS)
            return 0

    monkeypatch.setattr(worker_module.TaskProcess, "start", lambda self, task_id: Process())
    worker = TaskWorker(tmp_path)
    worker.start()
    assert started.wait(2)
    enqueue(store, queued, 2)

    worker.request_drain()
    wait_for_status(WorkerStore(tmp_path), WorkerStatus.DRAINING)
    finish.set()
    worker.join(2)

    assert not worker.is_alive()
    assert store.read_status(current) == TaskStatus.SUCCESS
    assert store.read_status(queued) == TaskStatus.QUEUED


def test_stopped_intent_survives_start_and_resumes_queued_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = TaskStore(tmp_path)
    state = WorkerStore(tmp_path)
    task_id = "20260715-120000-111111"
    enqueue(store, task_id, 1)
    state.write_intent(WorkerIntent.STOPPED)
    completed = threading.Event()

    class Process:
        pid = 4321

        def wait(self, timeout: float | None = None) -> int:
            store.transition(task_id, TaskStatus.RUNNING, TaskStatus.SUCCESS)
            completed.set()
            return 0

    monkeypatch.setattr(worker_module.TaskProcess, "start", lambda self, task_id: Process())
    worker = TaskWorker(tmp_path)
    worker.start()
    wait_for_status(state, WorkerStatus.STOPPED)

    assert store.read_status(task_id) == TaskStatus.QUEUED
    assert worker.is_alive()

    state.write_intent(WorkerIntent.RUNNING)
    assert completed.wait(2)
    worker.request_drain()
    worker.join(2)

    assert store.read_status(task_id) == TaskStatus.SUCCESS


def test_competing_worker_threads_execute_task_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = TaskStore(tmp_path)
    task_id = "20260715-120000-111111"
    enqueue(store, task_id, 1)
    starts = 0
    starts_lock = threading.Lock()
    completed = threading.Event()

    class Process:
        pid = 4321

        def wait(self, timeout: float | None = None) -> int:
            store.transition(task_id, TaskStatus.RUNNING, TaskStatus.SUCCESS)
            completed.set()
            return 0

    def start_process(self, requested_task_id: str):
        nonlocal starts
        with starts_lock:
            starts += 1
        return Process()

    monkeypatch.setattr(worker_module.TaskProcess, "start", start_process)
    workers = [TaskWorker(tmp_path), TaskWorker(tmp_path)]

    for worker in workers:
        worker.start()
    assert completed.wait(2)
    for worker in workers:
        worker.request_drain()
        worker.join(2)

    assert starts == 1
    assert store.read_status(task_id) == TaskStatus.SUCCESS


def test_enqueue_after_idle_scan_is_woken_without_lost_work(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = TaskStore(tmp_path)
    task_id = "20260715-120000-111111"
    completed = threading.Event()

    class Process:
        pid = 4321

        def wait(self, timeout: float | None = None) -> int:
            store.transition(task_id, TaskStatus.RUNNING, TaskStatus.SUCCESS)
            completed.set()
            return 0

    monkeypatch.setattr(worker_module.TaskProcess, "start", lambda self, task_id: Process())
    worker = TaskWorker(tmp_path)
    worker.start()
    wait_for_status(WorkerStore(tmp_path), WorkerStatus.IDLE)

    enqueue(store, task_id, 1)
    worker.wake()
    assert completed.wait(2)
    worker.request_drain()
    worker.join(2)

    assert store.read_status(task_id) == TaskStatus.SUCCESS


def counting_idle_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TaskWorker, list[int]]:
    worker = TaskWorker(tmp_path)
    scans: list[int] = []
    reconcile = worker._processes.reconcile
    monkeypatch.setattr(worker._wake, "wait", lambda timeout=None: False)
    monkeypatch.setattr(worker._processes, "reconcile", lambda: scans.append(1) or reconcile())
    for _ in range(3):
        worker._work_once(1)
    return worker, scans


def test_idle_worker_skips_scans_until_the_tasks_directory_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, scans = counting_idle_worker(tmp_path, monkeypatch)
    idle_scans = len(scans)

    worker._work_once(1)
    assert len(scans) == idle_scans

    threading.Event().wait(0.05)
    (tmp_path / "tasks" / "20260715-120000-111111").mkdir()
    worker._work_once(1)
    assert len(scans) == idle_scans + 1

    worker.wake()
    worker._work_once(1)
    assert len(scans) == idle_scans + 2


def test_idle_worker_rescans_after_the_rescan_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker, scans = counting_idle_worker(tmp_path, monkeypatch)
    idle_scans = len(scans)
    worker._idle_rescan_at = 0.0

    worker._work_once(1)

    assert len(scans) == idle_scans + 1


def wait_for_status(store: WorkerStore, expected: WorkerStatus) -> None:
    for _ in range(100):
        state = store.read_state()
        if state is not None and state.status == expected:
            return
        threading.Event().wait(0.01)
    raise AssertionError(f"worker did not reach {expected.value}")


def test_registry_keeps_one_live_worker_per_bench(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = []

    class Worker:
        def __init__(self, bench_root: Path) -> None:
            self.bench_root = bench_root
            self.started = False
            self.woken = False
            self.draining = False
            created.append(self)

        def start(self) -> None:
            self.started = True

        def is_alive(self) -> bool:
            return self.started

        def wake(self) -> None:
            self.woken = True

        def request_drain(self) -> None:
            self.draining = True

    monkeypatch.setattr(worker_module, "TaskWorker", Worker)
    registry = WorkerRegistry()

    first = registry.start(tmp_path)
    second = registry.start(tmp_path)

    assert first is second
    assert len(created) == 1
    assert registry.wake(tmp_path) is True
    assert first.woken is True
    registry.request_drain()
    assert first.draining is True


def test_signal_handler_requests_drain_before_previous_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = []
    handlers = {}
    registry = WorkerRegistry()
    monkeypatch.setattr(registry, "request_drain", lambda: events.append("drain"))
    monkeypatch.setattr(
        signal,
        "getsignal",
        lambda signum: lambda received, frame: events.append(("previous", received)),
    )
    monkeypatch.setattr(
        signal,
        "signal",
        lambda signum, handler: handlers.setdefault(signum, handler),
    )

    registry.install_signal_handlers()
    handlers[signal.SIGTERM](signal.SIGTERM, None)

    assert events == ["drain", ("previous", signal.SIGTERM)]


def test_signal_handler_preserves_default_process_termination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = []
    handlers = {}
    registry = WorkerRegistry()
    monkeypatch.setattr(registry, "request_drain", lambda: events.append("drain"))
    monkeypatch.setattr(signal, "getsignal", lambda signum: signal.SIG_DFL)
    monkeypatch.setattr(
        signal,
        "signal",
        lambda signum, handler: handlers.__setitem__(signum, handler),
    )
    monkeypatch.setattr(worker_module.os, "getpid", lambda: 4321)
    killed = threading.Event()

    def kill(pid, signum):
        events.append(("kill", pid, signum))
        killed.set()

    monkeypatch.setattr(
        worker_module.os,
        "kill",
        kill,
    )

    registry.install_signal_handlers()
    handlers[signal.SIGTERM](signal.SIGTERM, None)

    assert killed.wait(1)
    assert events == ["drain", ("kill", 4321, signal.SIGTERM)]
    assert handlers[signal.SIGTERM] == signal.SIG_DFL


def test_a_draining_registry_starts_no_worker(tmp_path):
    registry = WorkerRegistry()
    registry.request_drain()

    assert registry.start(tmp_path) is None
    assert registry.wake(tmp_path) is False
