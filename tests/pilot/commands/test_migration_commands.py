from unittest.mock import MagicMock, patch

import pytest

from pilot.commands.migration.dismiss import DismissMigrationCommand
from pilot.commands.migration.restore import RestoreMigrationCommand
from pilot.commands.migration.retry import RetryMigrationCommand
from pilot.commands.migration.skip_patch import SkipPatchMigrationCommand
from pilot.commands.migration.status import MigrationStatusCommand
from pilot.core.bench.migration.state import get_state
from pilot.exceptions import BenchError
from pilot.internal.tasks.models import TaskStatus


@pytest.fixture(autouse=True)
def worker():
    with patch("pilot.managers.task.TaskWorkerControl") as control:
        control.return_value.is_stopped = False
        yield control.return_value


def _operation(state: str, actions: tuple[str, ...] = (), patch_name: str | None = None) -> MagicMock:
    return MagicMock(
        id="op-1",
        kind="update",
        state=get_state(state),
        available_actions=list(actions),
        diagnosis={"message": "Column missing", "patch": patch_name},
        failed_site="site1.local",
        pending_action=None,
        **{"get_task_status.return_value": None},
    )


def _bench(current: MagicMock | None, final_state: str = "completed") -> MagicMock:
    bench = MagicMock()
    bench.config.name = "main"
    bench.config.production.enabled = True
    bench.migrations.current.return_value = current
    bench.migrations.follow.return_value = _operation(final_state)
    return bench


@pytest.mark.parametrize(
    ("command", "queue", "final_state"),
    [
        (RetryMigrationCommand, "queue_retry", "completed"),
        (RestoreMigrationCommand, "queue_restore", "reverted"),
        (DismissMigrationCommand, "queue_dismiss", "dismissed"),
    ],
)
def test_action_queues_and_follows_to_its_end_state(command, queue: str, final_state: str) -> None:
    operation = _operation("needs_attention")
    bench = _bench(operation, final_state)

    command(bench=bench).run()

    getattr(operation, queue).assert_called_once_with()
    bench.migrations.follow.assert_called_once()


def test_skip_patch_passes_the_named_patch() -> None:
    operation = _operation("needs_attention")

    SkipPatchMigrationCommand(bench=_bench(operation), patch="frappe.patches.p1").run()

    operation.queue_bypass_patch.assert_called_once_with("frappe.patches.p1", "site1.local")


def test_action_fails_when_the_migration_pauses_again() -> None:
    bench = _bench(_operation("needs_attention"), "needs_attention")
    bench.migrations.follow.return_value = _operation("needs_attention", ("restore",))

    with pytest.raises(BenchError, match="pilot -b main migration restore"):
        RetryMigrationCommand(bench=bench).run()


def test_action_without_a_migration_fails() -> None:
    with pytest.raises(BenchError, match="No migration"):
        RetryMigrationCommand(bench=_bench(None)).run()


def test_status_shows_failure_and_next_commands(capsys) -> None:
    operation = _operation("needs_attention", ("retry", "skip-patch"), patch_name="frappe.patches.p1")

    MigrationStatusCommand(bench=_bench(operation)).run()

    output = capsys.readouterr().out
    assert "Failed site: site1.local" in output
    assert "Error: Column missing" in output
    assert "Next: pilot -b main migration skip-patch frappe.patches.p1" in output


def test_action_refuses_when_task_worker_is_stopped(worker) -> None:
    operation = _operation("needs_attention")
    worker.is_stopped = True

    with pytest.raises(BenchError, match="pilot tasks start"):
        RetryMigrationCommand(bench=_bench(operation)).run()

    operation.queue_retry.assert_not_called()


def test_action_shows_why_its_task_failed() -> None:
    operation = _operation("needs_attention")
    operation.queue_bypass_patch.return_value = "task-9"
    bench = _bench(operation)
    paused = _operation("needs_attention", ("dismiss",))
    paused.get_task_status.return_value = TaskStatus.FAILED
    bench.migrations.follow.return_value = paused

    with (
        patch("pilot.managers.task.TaskReader.read_output", return_value=["bypass-patch failed"]),
        pytest.raises(BenchError, match=r"(?s)Action task task-9 failed:.*bypass-patch failed"),
    ):
        SkipPatchMigrationCommand(bench=bench, patch="frappe.patches.p1").run()


def test_action_refuses_another_migration_than_the_one_named() -> None:
    operation = _operation("needs_attention")

    with pytest.raises(BenchError, match="op-0 is no longer"):
        RetryMigrationCommand(bench=_bench(operation), operation_id="op-0").run()

    operation.queue_retry.assert_not_called()


def test_printed_commands_name_the_migration_and_site(capsys) -> None:
    operation = _operation("needs_attention", ("skip-patch",), patch_name="frappe.patches.p1")

    MigrationStatusCommand(bench=_bench(operation)).run()

    assert (
        "pilot -b main migration skip-patch frappe.patches.p1 --site site1.local --operation-id op-1"
        in capsys.readouterr().out
    )
