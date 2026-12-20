import json
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from pilot.core.bench.migration.operation import MigrationOperation
from pilot.core.bench.migration.state import (
    MigrationStateError,
    PatchMismatchError,
    RestoreUnavailableError,
    get_state,
)
from pilot.core.bench.migration.store import MigrationStore
from pilot.internal.tasks.models import TaskStatus


@pytest.fixture
def store(tmp_path: Path) -> MigrationStore:
    bench = MagicMock()
    bench.path = tmp_path
    return MigrationStore(bench)


def _paused(store: MigrationStore, state: str = "needs_attention", patch_name: str | None = None):
    operation = store.create_site_migrate("site1.localhost")
    operation.state = get_state(state)
    operation.failed_site = "site1.localhost"
    operation.diagnosis = {"message": "boom", "patch": patch_name}
    store.save(operation)
    return operation


def _with_can_revert(value: bool):
    return patch.object(MigrationOperation, "can_revert", new_callable=PropertyMock, return_value=value)


def test_available_actions_match_the_paused_state(store: MigrationStore) -> None:
    with _with_can_revert(True):
        assert _paused(store, patch_name="frappe.patches.p1").available_actions == [
            "retry",
            "skip-patch",
            "restore",
            "dismiss",
        ]


def test_available_actions_after_a_failed_restore(store: MigrationStore) -> None:
    with _with_can_revert(False):
        assert _paused(store, "revert_failed").available_actions == ["dismiss"]


def test_queue_retry_queues_the_task_and_records_it(store: MigrationStore) -> None:
    operation = _paused(store)

    with patch("pilot.tasks.retry_update.RetryUpdateTask.queue", return_value="task-1") as queue:
        assert operation.queue_retry() == "task-1"

    queue.assert_called_once_with(
        operation.bench, operation_id=operation.id, resource_key=operation.resource_keys
    )
    assert store.get(operation.id).task_ids == {"retry": "task-1"}


def test_queue_retry_refuses_outside_needs_attention(store: MigrationStore) -> None:
    operation = _paused(store, "revert_failed")

    with pytest.raises(MigrationStateError, match="not allowed"):
        operation.queue_retry()


def test_queue_restore_refuses_when_nothing_can_be_reverted(store: MigrationStore) -> None:
    operation = _paused(store)

    with _with_can_revert(False), pytest.raises(RestoreUnavailableError):
        operation.queue_restore()


def test_queue_bypass_patch_refuses_another_patch(store: MigrationStore) -> None:
    operation = _paused(store, patch_name="frappe.patches.p1")

    with pytest.raises(PatchMismatchError):
        operation.queue_bypass_patch("frappe.patches.p2", "site1.localhost")


def _snapshots(store: MigrationStore, *steps: tuple[str, bool]) -> None:
    """Make store.get return one snapshot per (state, is_paused) step; a paused one is read twice."""
    snapshots = []
    for state, paused in steps:
        snapshot = MagicMock(
            state=get_state(state), is_resolved=get_state(state).is_terminal, is_paused=paused
        )
        snapshot.to_dict.return_value = {"state": state}
        snapshots += [snapshot, snapshot] if paused else [snapshot]
    store.get = MagicMock(side_effect=snapshots)


def test_follow_reports_each_state_until_the_migration_ends(store: MigrationStore) -> None:
    _snapshots(store, ("migrating", False), ("migrating", False), ("completed", False))
    labels = []

    with patch("pilot.core.bench.migration.store.time.sleep"):
        operation = store.follow("op-1", labels.append)

    assert operation.state == "completed"
    assert labels == ["Migrating", "Completed"]


def test_follow_waits_while_a_failure_is_still_at_work(store: MigrationStore) -> None:
    _snapshots(store, ("needs_attention", False), ("reverting_apps", False), ("reverted", False))

    with patch("pilot.core.bench.migration.store.time.sleep"):
        operation = store.follow("op-1", lambda label: None)

    assert operation.state == "reverted"


def test_follow_returns_the_snapshot_that_waits_for_a_decision(store: MigrationStore) -> None:
    _snapshots(store, ("migrating", False), ("needs_attention", True))

    with patch("pilot.core.bench.migration.store.time.sleep"):
        operation = store.follow("op-1", lambda label: None)

    assert operation.state == "needs_attention"
    assert store.get.call_count == 3


def test_follow_ignores_a_paused_snapshot_that_has_since_moved_on(store: MigrationStore) -> None:
    stale = MagicMock(state=get_state("needs_attention"), is_resolved=False, is_paused=True)
    stale.to_dict.return_value = {"state": "needs_attention"}
    moved = MagicMock(state=get_state("migrating"), is_resolved=False, is_paused=False)
    moved.to_dict.return_value = {"state": "migrating"}
    done = MagicMock(state=get_state("completed"), is_resolved=True)
    store.get = MagicMock(side_effect=[stale, moved, moved, done])

    with patch("pilot.core.bench.migration.store.time.sleep"):
        operation = store.follow("op-1", lambda label: None)

    assert operation.state == "completed"


def _with_task_status(status: TaskStatus):
    return patch.object(MigrationOperation, "get_task_status", return_value=status)


def test_failure_is_not_paused_while_its_chain_task_still_runs(store: MigrationStore) -> None:
    operation = _paused(store)
    operation.chain = [{"command": "migrate", "task_id": "task-1"}]

    with _with_task_status(TaskStatus.RUNNING):
        assert operation.is_paused is False


def test_failure_is_paused_once_its_task_has_ended(store: MigrationStore) -> None:
    operation = _paused(store)
    operation.chain = [{"command": "migrate", "task_id": "task-1"}]
    operation.task_ids = {"retry": "task-2"}

    with _with_task_status(TaskStatus.FAILED):
        assert operation.is_paused is True


def test_queue_bypass_patch_refuses_another_site(store: MigrationStore) -> None:
    operation = _paused(store, patch_name="frappe.patches.p1")

    with pytest.raises(PatchMismatchError, match=r"site1\.localhost"):
        operation.queue_bypass_patch("frappe.patches.p1", "site2.localhost")


def test_task_without_a_status_file_is_not_active(store: MigrationStore) -> None:
    operation = _paused(store)
    task_id = "20260101-000000-abcdef"
    task_dir = store.bench.path / "tasks" / task_id
    task_dir.mkdir(parents=True)
    (task_dir / "meta.json").write_text(
        json.dumps(
            {
                "task_id": task_id,
                "command": "migrate",
                "queued_at": "2026-01-01T00:00:00+00:00",
                "finished_at": "2026-01-01T00:01:00+00:00",
                "exit_code": 1,
            }
        )
    )
    operation.chain = [{"command": "migrate", "task_id": task_id}]

    assert operation.get_task_status(task_id) is None
    assert operation.is_chain_task_active is False


def test_bypass_patch_refuses_when_another_site_failed_since_it_was_queued(store: MigrationStore) -> None:
    operation = _paused(store, patch_name="frappe.patches.p1")
    operation.failed_site = "site2.localhost"

    with (
        patch("pilot.internal.command.run_command") as run_command,
        pytest.raises(MigrationStateError, match=r"now site2\.localhost"),
    ):
        operation.bypass_patch("frappe.patches.p1", "site1.localhost")

    run_command.assert_not_called()
