from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from pilot.internal.tasks.store import TaskStore
from pilot.managers.task.models import TaskStatus

TASK_ID = "20260715-120000-aabbcc"


def create_running_task(bench_root: Path) -> TaskStore:
    store = TaskStore(bench_root)
    store.create_queued(
        {
            "task_id": TASK_ID,
            "command": "build",
            "args": {},
            "command_argv": ["bench", "build"],
            "queued_at": "2026-07-15T12:00:00+00:00",
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "failure": None,
            "bench_root": str(bench_root),
        }
    )
    assert store.transition(TASK_ID, TaskStatus.QUEUED, TaskStatus.RUNNING)
    return store


def stop_group(pgid: int) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signal.SIGKILL)


def test_watchdog_defers_for_tasks_and_signals_only_its_own_process(tmp_path: Path) -> None:
    store = create_running_task(tmp_path)
    admin_code = (
        "import sys,time; from pathlib import Path; "
        "from admin.backend.watchdog import AdminIdleWatchdog,AdminProcessOwner; "
        "AdminIdleWatchdog(Path(sys.argv[1]),0.1,AdminProcessOwner.current())._watch(); "
        "time.sleep(60)"
    )
    admin = subprocess.Popen([sys.executable, "-c", admin_code, str(tmp_path)], start_new_session=True)
    workload = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)

    try:
        time.sleep(0.35)
        assert admin.poll() is None
        assert workload.poll() is None

        assert store.transition(TASK_ID, TaskStatus.RUNNING, TaskStatus.SUCCESS)
        admin.wait(timeout=5)

        assert admin.returncode == -signal.SIGTERM
        assert workload.poll() is None
    finally:
        stop_group(admin.pid)
        stop_group(workload.pid)
        if admin.poll() is None:
            admin.wait(timeout=5)
        if workload.poll() is None:
            workload.wait(timeout=5)
