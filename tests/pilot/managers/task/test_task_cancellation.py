from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from pilot.core.notification import events
from pilot.exceptions import TaskConflictError, TaskNotRunningError
from pilot.internal.tasks.callbacks import BoundedCallback, CallbackOperations
from pilot.internal.tasks.process import TaskProcess, TaskProcessRecord
from pilot.internal.tasks.process_identity import ProcessInspector
from pilot.internal.tasks.store import TaskStore
from pilot.managers.task.models import TaskStatus
from pilot.tasks import TaskRunner

TASK_ID = "20260715-120000-aabbcc"


def create_running_task(bench_root: Path) -> TaskStore:
    store = TaskStore(bench_root)
    store.create_queued(
        {
            "task_id": TASK_ID,
            "command": "build",
            "args": {},
            "command_argv": [sys.executable, "-c", "pass"],
            "queued_at": "2026-07-15T12:00:00+00:00",
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "failure": None,
            "bench_root": str(bench_root),
        },
        {
            "secrets.json": '{"admin_password":"secret"}',
            "callbacks.json": '{"on_success":null}',
        },
    )
    assert store.transition(TASK_ID, TaskStatus.QUEUED, TaskStatus.RUNNING)
    return store


def start_owned_process(
    store: TaskStore,
    argv: list[str],
    launch_id: str = "cancellation-test",
) -> subprocess.Popen:
    process = subprocess.Popen(
        argv,
        start_new_session=True,
        env={**os.environ, "BENCH_TASK_LAUNCH_ID": launch_id},
    )
    identity = ProcessInspector().capture(process.pid, argv, launch_id)
    record = TaskProcessRecord(TASK_ID, argv, identity)
    store.write_process(TASK_ID, process.pid, record.to_dict())
    return process


def stop_process_group(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait(timeout=5)


def pid_is_running(pid: int) -> bool:
    """Asks ps, which also works on macOS."""
    result = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    state = result.stdout.strip()
    return bool(state) and not state.startswith("Z")


def test_cancel_terminates_only_the_verified_task_group(tmp_path: Path) -> None:
    store = create_running_task(tmp_path)
    task = start_owned_process(
        store,
        [sys.executable, "-c", "import time; time.sleep(60)"],
    )
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )

    try:
        TaskProcess(tmp_path).cancel(TASK_ID, grace_seconds=0.1)
        task.wait(timeout=5)
        TaskProcess(tmp_path).reconcile()

        assert store.read_status(TASK_ID) == TaskStatus.KILLED
        assert store.read_process(TASK_ID) is None
        assert not (store.task_dir(TASK_ID) / "secrets.json").exists()
        assert not (store.task_dir(TASK_ID) / "callbacks.json").exists()
        assert unrelated.poll() is None
    finally:
        stop_process_group(task)
        stop_process_group(unrelated)


def test_cancel_queued_task_runs_cancel_callback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = tmp_path / "cancelled.marker"

    def mark_cancelled(operations: CallbackOperations, args: dict) -> None:
        marker.write_text(operations.meta["task_id"])

    store = TaskStore(tmp_path)
    store.create_queued(
        {
            "task_id": TASK_ID,
            "command": "build",
            "args": {},
            "command_argv": [sys.executable, "-c", "pass"],
            "queued_at": "2026-07-15T12:00:00+00:00",
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "failure": None,
            "bench_root": str(tmp_path),
        },
        {
            "callbacks.json": ('{"on_cancel":{"operation":"test-cancel","args":{}}}'),
        },
        resource_key="site:new.localhost",
    )
    monkeypatch.setitem(CallbackOperations.operations, "test-cancel", mark_cancelled)
    monkeypatch.setattr(BoundedCallback, "run", lambda self: CallbackOperations(self.meta).run(self.spec))

    TaskRunner(tmp_path).kill(TASK_ID)

    assert not marker.exists()
    assert (store.task_dir(TASK_ID) / "callbacks.json").exists()
    with pytest.raises(TaskConflictError, match="already using resource"):
        store.create_queued(
            {
                **store.read_metadata(TASK_ID),
                "task_id": "20260715-120001-bbccdd",
            },
            resource_key="site:new.localhost",
        )

    TaskProcess(tmp_path).reconcile()

    assert marker.read_text() == TASK_ID
    assert store.read_status(TASK_ID) == TaskStatus.KILLED
    assert not (store.task_dir(TASK_ID) / "callbacks.json").exists()


def test_cancel_force_kills_a_term_resistant_task_group(tmp_path: Path) -> None:
    child_pid_path = tmp_path / "child.pid"
    code = (
        "import signal,subprocess,sys,time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "child=subprocess.Popen([sys.executable,'-c',"
        "'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)']); "
        "Path(sys.argv[1]).write_text(str(child.pid)); time.sleep(60)"
    )
    argv = [sys.executable, "-c", code, str(child_pid_path)]
    store = create_running_task(tmp_path)
    task = start_owned_process(store, argv)

    try:
        deadline = time.monotonic() + 5
        while not child_pid_path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        child_pid = int(child_pid_path.read_text())

        TaskProcess(tmp_path).cancel(TASK_ID, grace_seconds=0.1)
        task.wait(timeout=5)

        deadline = time.monotonic() + 5
        while pid_is_running(child_pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not pid_is_running(child_pid)
        assert store.read_status(TASK_ID) == TaskStatus.KILLED
        assert store.read_process(TASK_ID) is None
    finally:
        stop_process_group(task)


def test_cancel_kills_nested_command_session(tmp_path: Path) -> None:
    child_pid_path = tmp_path / "nested-child.pid"
    nested_code = (
        "import os,signal,sys,time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)"
    )
    task_code = (
        "import sys; from pilot.internal.command import run_command; "
        "run_command([sys.executable,'-c',sys.argv[1],sys.argv[2]])"
    )
    argv = [sys.executable, "-c", task_code, nested_code, str(child_pid_path)]
    store = create_running_task(tmp_path)
    task = start_owned_process(store, argv)

    try:
        deadline = time.monotonic() + 5
        # The file exists for a moment before the pid is in it.
        while not (child_pid_path.exists() and child_pid_path.read_text()) and time.monotonic() < deadline:
            time.sleep(0.01)
        child_pid = int(child_pid_path.read_text())

        TaskProcess(tmp_path).cancel(TASK_ID, grace_seconds=0.1)
        task.wait(timeout=5)

        deadline = time.monotonic() + 5
        while pid_is_running(child_pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not pid_is_running(child_pid)
        assert store.read_status(TASK_ID) == TaskStatus.KILLED
    finally:
        stop_process_group(task)


def test_cancel_lets_the_cancel_callback_finish(tmp_path: Path) -> None:
    marker = tmp_path / "callback.done"
    ready = tmp_path / "wrapper.ready"
    callback_code = "import sys,time; time.sleep(1.5); open(sys.argv[1], 'w').write('done')"
    wrapper_code = (
        "import os,signal,subprocess,sys; "
        "signal.signal(signal.SIGTERM, lambda *_: None); "
        "command = subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
        "open(sys.argv[3], 'w').close(); command.wait(); "
        "subprocess.run([sys.executable,'-c',sys.argv[1],sys.argv[2]], start_new_session=True, "
        "env={**os.environ,'BENCH_TASK_CALLBACK':'1'})"
    )
    argv = [sys.executable, "-c", wrapper_code, callback_code, str(marker), str(ready)]
    store = create_running_task(tmp_path)
    task = start_owned_process(store, argv)

    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        started = time.monotonic()
        TaskProcess(tmp_path).cancel(TASK_ID, grace_seconds=1.0)
        assert time.monotonic() - started < 1.5
        task.wait(timeout=10)

        assert marker.read_text() == "done"
        assert store.read_status(TASK_ID) == TaskStatus.KILLED
    finally:
        stop_process_group(task)


def test_cancel_does_not_signal_a_stale_process_identity(tmp_path: Path) -> None:
    store = create_running_task(tmp_path)
    argv = [sys.executable, "-c", "import time; time.sleep(60)"]
    process = start_owned_process(store, argv)
    record = TaskProcessRecord.from_dict(store.read_process(TASK_ID))
    stale = TaskProcessRecord(
        TASK_ID,
        argv,
        replace(record.identity, start_ticks=-1),
    )
    store.write_process(TASK_ID, process.pid, stale.to_dict())

    try:
        TaskRunner(tmp_path).kill(TASK_ID)

        assert process.poll() is None
        assert store.read_status(TASK_ID) == TaskStatus.FAILED
        assert store.read_metadata(TASK_ID)["failure"] == {"code": "task_interrupted"}
        assert store.read_process(TASK_ID) is None
    finally:
        stop_process_group(process)


def test_cancel_fails_closed_for_malformed_process_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = create_running_task(tmp_path)
    task_dir = store.task_dir(TASK_ID)
    (task_dir / "process.json").write_text("{}")
    monkeypatch.setattr(
        os,
        "killpg",
        lambda *args: pytest.fail("an unverified process group was signalled"),
    )

    with pytest.raises(TaskNotRunningError, match="ownership is unavailable"):
        TaskRunner(tmp_path).kill(TASK_ID)

    assert store.read_status(TASK_ID) == TaskStatus.RUNNING
    assert (task_dir / "process.json").exists()


def test_a_task_claimed_by_a_worker_that_stopped_before_starting_it_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reported = []
    monkeypatch.setattr(events, "task_failed", lambda bench_root, meta: reported.append(meta["task_id"]))
    store = create_running_task(tmp_path)
    assert not (store.task_dir(TASK_ID) / "process.json").exists()

    assert TaskProcess(tmp_path).reconcile() is None

    assert store.read_status(TASK_ID) == TaskStatus.FAILED
    assert store.read_metadata(TASK_ID)["failure"] == {"code": "task_interrupted"}
    assert reported == [TASK_ID]


# Without line breaks: ps on macOS escapes them, so the wrapper's arguments would not match.
# Starts a child and records its pid. Options: "cleared" environment, "detached" session, "resistant" to SIGTERM.
CHILD_CODE = (
    "import signal,sys,time; from pathlib import Path; "
    "len(sys.argv) > 2 and signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    "Path(sys.argv[1]).touch(); time.sleep(60)"
)
PARENT_CODE = (
    "import subprocess,sys,time; from pathlib import Path; "
    "options, pid_file = sys.argv[3:], Path(sys.argv[2]); ready = pid_file.with_name('ready'); "
    "child = subprocess.Popen([sys.executable,'-c',sys.argv[1],str(ready),*(['x'] if 'resistant' in options else [])],"
    " env={} if 'cleared' in options else None, start_new_session='detached' in options); "
    "[time.sleep(0.01) for _ in iter(ready.exists, True)]; "
    "pid_file.write_text(str(child.pid)); child.wait()"
)


def start_parent(store: TaskStore, folder: Path, *options: str) -> tuple[subprocess.Popen, int]:
    """A task process with a child, and the pid of the child."""
    path = folder / "child.pid"
    task = start_owned_process(store, [sys.executable, "-c", PARENT_CODE, CHILD_CODE, str(path), *options])
    return task, read_child_pid(path)


def kill_and_wait(process: subprocess.Popen) -> None:
    process.kill()
    process.wait(timeout=5)


def read_child_pid(path: Path) -> int:
    deadline = time.monotonic() + 5
    while not (path.exists() and path.read_text()) and time.monotonic() < deadline:
        time.sleep(0.01)
    return int(path.read_text())


def hide_environment(monkeypatch: pytest.MonkeyPatch, manager: TaskProcess, pid: int) -> None:
    backend = manager._inspector._backend
    read_environment = backend.has_environment_entry

    def fail_to_read(read_pid: int, entry: str) -> bool:
        if read_pid == pid:
            raise PermissionError(pid)
        return read_environment(read_pid, entry)

    monkeypatch.setattr(backend, "has_environment_entry", fail_to_read)


def test_cancel_signals_nothing_while_a_process_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, manager = create_running_task(tmp_path), TaskProcess(tmp_path)
    task, child_pid = start_parent(store, tmp_path)
    try:
        with monkeypatch.context() as patch:
            hide_environment(patch, manager, child_pid)
            with pytest.raises(TaskNotRunningError, match="ownership changed"):
                manager.cancel(TASK_ID, grace_seconds=0.1)

        assert task.poll() is None
        assert pid_is_running(child_pid)
        assert store.read_status(TASK_ID) == TaskStatus.RUNNING
        assert store.read_process(TASK_ID) is not None

        manager.cancel(TASK_ID, grace_seconds=1)
        assert store.read_status(TASK_ID) == TaskStatus.KILLED
        assert not pid_is_running(child_pid)
    finally:
        stop_process_group(task)


def test_a_finished_task_blocks_the_queue_while_a_survivor_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, manager = create_running_task(tmp_path), TaskProcess(tmp_path)
    task, child_pid = start_parent(store, tmp_path)
    try:
        manager._mark_killed(TASK_ID)
        kill_and_wait(task)
        hide_environment(monkeypatch, manager, child_pid)

        assert manager.reconcile() == TASK_ID
        # Its callback could still run, so the end of the grace period does not release it.
        manager._unknown_since[TASK_ID] -= 61
        assert manager.reconcile() == TASK_ID
        assert store.read_process(TASK_ID) is not None
    finally:
        os.kill(child_pid, signal.SIGKILL)
    wait_until_clear(manager)
    assert store.read_process(TASK_ID) is None


def wait_until_clear(manager: TaskProcess) -> None:
    deadline = time.monotonic() + 5
    while manager.reconcile() is not None and time.monotonic() < deadline:
        time.sleep(0.05)


def test_a_running_task_blocks_the_queue_while_a_survivor_may_be_its_own(tmp_path: Path) -> None:
    store, manager = create_running_task(tmp_path), TaskProcess(tmp_path)
    task, child_pid = start_parent(store, tmp_path, "cleared")
    try:
        kill_and_wait(task)

        assert manager.reconcile() == TASK_ID
        # The grace period does not end a running task.
        manager._unknown_since[TASK_ID] -= 61
        assert manager.reconcile() == TASK_ID
        assert store.read_status(TASK_ID) == TaskStatus.RUNNING
    finally:
        os.kill(child_pid, signal.SIGKILL)
    wait_until_clear(manager)
    assert store.read_status(TASK_ID) == TaskStatus.FAILED


@pytest.mark.parametrize("options", [("cleared",), ("cleared", "resistant")])
def test_cancel_stops_a_child_that_cleared_its_environment(tmp_path: Path, options) -> None:
    store = create_running_task(tmp_path)
    task, child_pid = start_parent(store, tmp_path, *options)
    # Collect the wrapper, as its worker does.
    threading.Thread(target=task.wait, daemon=True).start()
    try:
        TaskProcess(tmp_path).cancel(TASK_ID, grace_seconds=0.5)

        assert not pid_is_running(child_pid)
        assert store.read_status(TASK_ID) == TaskStatus.KILLED
        assert store.read_process(TASK_ID) is None
    finally:
        stop_process_group(task)
        with contextlib.suppress(ProcessLookupError):
            os.kill(child_pid, signal.SIGKILL)


def test_cancel_stops_a_detached_child_that_can_no_longer_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, manager = create_running_task(tmp_path), TaskProcess(tmp_path)
    task, child_pid = start_parent(store, tmp_path, "detached")
    backend = manager._inspector._backend
    read_environment, reads = backend.has_environment_entry, []

    def read_once(pid: int, entry: str) -> bool:
        if pid == child_pid:
            reads.append(pid)
            if len(reads) > 1:
                raise PermissionError(pid)
        return read_environment(pid, entry)

    monkeypatch.setattr(backend, "has_environment_entry", read_once)
    try:
        manager.cancel(TASK_ID, grace_seconds=0.5)

        assert len(reads) > 1
        assert not pid_is_running(child_pid)
    finally:
        stop_process_group(task)
        with contextlib.suppress(ProcessLookupError):
            os.kill(child_pid, signal.SIGKILL)


def test_cancel_keeps_the_record_when_the_processes_can_no_longer_be_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, manager = create_running_task(tmp_path), TaskProcess(tmp_path)
    task, child_pid = start_parent(store, tmp_path, "resistant")
    mark_killed = manager._mark_killed

    def fail_to_list(*_: object) -> list[int]:
        raise OSError("cannot list processes")

    def mark_and_break(task_id: str) -> None:
        mark_killed(task_id)
        monkeypatch.setattr(manager._inspector._backend, "find_pids", fail_to_list)

    monkeypatch.setattr(manager, "_mark_killed", mark_and_break)
    try:
        manager.cancel(TASK_ID, grace_seconds=0.2)

        assert store.read_status(TASK_ID) == TaskStatus.KILLED
        assert store.read_process(TASK_ID) is not None
    finally:
        stop_process_group(task)
        os.kill(child_pid, signal.SIGKILL)
