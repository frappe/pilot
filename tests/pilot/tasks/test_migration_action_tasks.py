from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from pilot.tasks.bypass_patch import BypassPatchTask
from pilot.tasks.dismiss_migration import DismissMigrationTask
from pilot.tasks.retry_update import RetryUpdateTask
from pilot.tasks.revert_migration import RevertMigrationTask


@pytest.mark.parametrize(
    ("task_class", "extra"),
    [(RetryUpdateTask, {}), (RevertMigrationTask, {}), (BypassPatchTask, {"patch": "app.patches.one", "site": "site1.localhost"})],
)
def test_an_action_hands_its_locks_to_the_chain_from_its_own_id(
    tmp_path: Path, monkeypatch, task_class, extra
) -> None:
    """The API records the action's id only after it queued the task, so the task cannot read it from there."""
    bench = MagicMock()
    operation = bench.migrations.get.return_value
    operation.task_ids = {}
    monkeypatch.setenv("BENCH_TASK_ID", "20261027-000000-aaaaaa")

    task_class(bench=bench, bench_root=tmp_path, operation_id="op1", **extra).run()

    operation.enqueue_next.assert_called_once_with(handoff_from="20261027-000000-aaaaaa")


def test_dismiss_records_its_task_and_queues_nothing(tmp_path: Path, monkeypatch) -> None:
    bench = MagicMock()
    operation = bench.migrations.get.return_value
    operation.task_ids = {}
    monkeypatch.setenv("BENCH_TASK_ID", "20261027-000000-aaaaaa")

    DismissMigrationTask(bench=bench, bench_root=tmp_path, operation_id="op1").run()

    operation.dismiss.assert_called_once_with()
    operation.enqueue_next.assert_not_called()
    assert operation.task_ids["dismiss"] == "20261027-000000-aaaaaa"


def test_a_bypass_without_a_site_cannot_be_queued() -> None:
    """Bypass tasks recorded before the site was carried cannot be retried with the site check off."""
    with pytest.raises(ValueError, match="site"):
        BypassPatchTask.get_queued_task(MagicMock(), {"operation_id": "op1", "patch": "app.patches.one"})


def test_a_bypass_passes_its_site_as_a_flag() -> None:
    """Tasks queued before the site was required pass it as --site."""
    from pilot.internal.tasks.authoring import task_argv_suffix

    args = {"operation_id": "op1", "patch": "app.patches.one", "site": "site1.localhost"}

    assert task_argv_suffix(BypassPatchTask, args)[-2:] == ["--site", "site1.localhost"]
