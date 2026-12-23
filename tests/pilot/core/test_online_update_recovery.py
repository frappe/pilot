"""Tests for when Pilot recovers an interrupted online update by itself."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from pilot.core.bench import Bench
from pilot.core.bench.online_update_record import (
    FILE_NAME,
    OnlineUpdateRecord,
    UpdatePhase,
    online_update_lock,
)
from pilot.core.bench.online_update_recovery import AutomaticRecovery
from pilot.core.server.daemon.recovery import RecoveryWatch
from pilot.internal.tasks.store import TaskStore
from pilot.managers.task import TaskStatus
from pilot.tasks.online_update import OnlineUpdateTask
from tests.pilot.managers.test_managers_extra import make_bench


@pytest.fixture
def bench(tmp_path: Path, monkeypatch) -> Bench:
    monkeypatch.setattr("pilot.internal.tasks.worker.task_workers.wake", lambda bench_root: True)
    bench = make_bench(tmp_path)
    bench.config.write(tmp_path)
    return bench


@pytest.fixture
def raised(monkeypatch) -> MagicMock:
    raised = MagicMock()
    monkeypatch.setattr("pilot.core.notification.events.raise_event", raised)
    return raised


def _save_record(bench: Bench, phase: UpdatePhase = UpdatePhase.UPDATING) -> None:
    OnlineUpdateRecord(bench.path / FILE_NAME, release="r1", phase=phase).save()


def _run(bench: Bench) -> str | None:
    return AutomaticRecovery(bench.path).run()


def _fail(bench: Bench, task_id: str) -> None:
    store = TaskStore(bench.path)
    store.transition(task_id, TaskStatus.QUEUED, TaskStatus.RUNNING, {})
    store.transition(task_id, TaskStatus.RUNNING, TaskStatus.FAILED, {})


def _skip_wait(bench: Bench) -> None:
    record = OnlineUpdateRecord.load(bench.path)
    assert record is not None
    record.next_recovery_at = 0
    record.save()


def test_an_interrupted_update_is_recovered_once_at_a_time(bench: Bench) -> None:
    _save_record(bench)

    task_id = _run(bench)

    assert task_id
    assert TaskStore(bench.path).read_metadata(task_id)["args"] == {"recover": True}
    assert _run(bench) is None


def test_an_update_that_runs_is_left_alone(bench: Bench) -> None:
    _save_record(bench)

    with online_update_lock(bench.path):
        assert _run(bench) is None


@pytest.mark.parametrize("phase", [None, UpdatePhase.UNFINISHED])
def test_a_free_bench_is_left_alone(bench: Bench, phase: UpdatePhase | None) -> None:
    if phase:
        _save_record(bench, phase)

    assert _run(bench) is None


def test_a_running_task_goes_first(bench: Bench) -> None:
    OnlineUpdateTask.queue(bench)
    _save_record(bench)

    assert _run(bench) is None


def test_failed_recoveries_wait_longer_and_then_an_operator_is_told_once(
    bench: Bench, raised: MagicMock
) -> None:
    _save_record(bench)

    for wait in AutomaticRecovery.waits_after_attempt:
        task_id = _run(bench)
        assert task_id
        _fail(bench, task_id)
        record = OnlineUpdateRecord.load(bench.path)
        assert record is not None and record.next_recovery_at == pytest.approx(time.time() + wait, abs=5)
        assert _run(bench) is None
        _skip_wait(bench)
    raised.assert_not_called()

    assert _run(bench) is None
    assert _run(bench) is None

    raised.assert_called_once()
    assert raised.call_args.kwargs["event"] == "online_update_stuck"


def test_a_failed_check_does_not_end_the_watch(bench: Bench) -> None:
    watch = RecoveryWatch(bench.path, threading.Event())
    watch.check_seconds = 0
    checks: list[int] = []

    def check(self) -> None:
        checks.append(1)
        if len(checks) == 2:
            watch.draining.set()
        raise OSError("disk")

    with patch.object(AutomaticRecovery, "run", check):
        watch.watch()

    assert len(checks) == 2
