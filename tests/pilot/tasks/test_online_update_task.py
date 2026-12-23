"""Tests for the task that updates a bench online or recovers such an update."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from pilot.core.bench import Bench
from pilot.core.bench.online_update import OnlineUpdate
from pilot.core.bench.online_update_record import FILE_NAME, OnlineUpdateRecord, UpdatePhase
from pilot.exceptions import OnlineUpdateActiveError, TaskConflictError
from pilot.tasks.build import BuildTask
from pilot.tasks.online_update import OnlineUpdateTask
from tests.pilot.managers.test_managers_extra import make_bench


@pytest.fixture
def bench(tmp_path: Path) -> Bench:
    return make_bench(tmp_path)


@pytest.fixture
def interrupted(bench: Bench) -> Bench:
    OnlineUpdateRecord(bench.path / FILE_NAME, release="r1", phase=UpdatePhase.UPDATING).save()
    return bench


def test_the_options_reach_the_update(bench: Bench) -> None:
    task = OnlineUpdateTask(bench=bench, bench_root=bench.path, watch=5, force=True)

    with (
        patch.object(OnlineUpdate, "run", autospec=True) as run,
        patch.object(OnlineUpdate, "recover") as recover,
    ):
        task.run()

    update = run.call_args.args[0]
    assert (update.watch_seconds, update.is_forced) == (5, True)
    recover.assert_not_called()


def test_a_recovery_does_not_start_an_update(bench: Bench) -> None:
    task = OnlineUpdateTask(bench=bench, bench_root=bench.path, recover=True)

    with patch.object(OnlineUpdate, "run") as run, patch.object(OnlineUpdate, "recover") as recover:
        task.run()

    recover.assert_called_once_with()
    run.assert_not_called()


def test_only_a_recovery_can_be_queued_after_an_interrupted_update(interrupted: Bench) -> None:
    with patch("pilot.internal.tasks.worker.task_workers.wake", return_value=True):
        with pytest.raises(OnlineUpdateActiveError):
            OnlineUpdateTask.queue(interrupted)

        assert OnlineUpdateTask.queue(interrupted, recover=True)

        with pytest.raises(TaskConflictError):
            OnlineUpdateTask.queue(interrupted, recover=True)


def test_a_queued_update_keeps_a_build_out(bench: Bench) -> None:
    with patch("pilot.internal.tasks.worker.task_workers.wake", return_value=True):
        OnlineUpdateTask.queue(bench)

        with pytest.raises(TaskConflictError):
            BuildTask.queue(bench)
