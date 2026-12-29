from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import ANY, Mock, patch

import pytest

from pilot.core.database.host import DatabaseHost
from pilot.exceptions import DatabaseError
from pilot.internal.tasks.authoring import run_task
from pilot.tasks.restart_database import RestartDatabaseTask
from pilot.tasks.set_innodb_buffer_pool_size import SetInnoDBBufferPoolSizeTask
from pilot.tasks.set_mariadb_memory_share import SetMariaDBMemoryShareTask
from pilot.tasks.set_max_database_connections import SetMaxDatabaseConnectionsTask
from pilot.tasks.set_performance_schema import SetPerformanceSchemaTask
from tests.pilot.commands.test_commands import make_bench

QUICK_ACTIONS = "pilot.core.database.host.handlers.DatabaseQuickActions"


def make_host_bench(tmp_path: Path) -> Mock:
    return Mock(database_host=DatabaseHost.for_config(Mock(), tmp_path))


def test_database_mutation_tasks_cannot_be_cancelled_while_running() -> None:
    assert RestartDatabaseTask.is_cancellable_while_running is False
    assert SetPerformanceSchemaTask.is_cancellable_while_running is False
    assert SetInnoDBBufferPoolSizeTask.is_cancellable_while_running is False
    assert SetMaxDatabaseConnectionsTask.is_cancellable_while_running is False


def test_restart_task_revalidates_and_runs_quick_action(tmp_path: Path) -> None:
    actions = Mock()
    task = RestartDatabaseTask(bench=make_host_bench(tmp_path), bench_root=tmp_path)

    with patch(QUICK_ACTIONS, return_value=actions):
        task.run()

    actions.restart.assert_called_once()


@pytest.mark.parametrize(
    ("state", "enabled"),
    [("enabled", True), ("disabled", False)],
)
def test_performance_schema_task_maps_strict_state_to_boolean(
    tmp_path: Path,
    state: str,
    enabled: bool,
    capsys,
) -> None:
    actions = Mock()
    restart = Mock()

    def set_performance_schema(value, *, restart_executor) -> bool:
        assert value is enabled
        restart_executor(restart)
        return True

    actions.set_performance_schema.side_effect = set_performance_schema
    task = SetPerformanceSchemaTask(
        bench=make_host_bench(tmp_path),
        bench_root=tmp_path,
        state=state,
    )

    with patch(QUICK_ACTIONS, return_value=actions):
        task.run()

    actions.set_performance_schema.assert_called_once_with(enabled, restart_executor=ANY)
    restart.assert_called_once()
    output = capsys.readouterr().out
    assert "STEP configure," in output
    assert "STEP restart," in output


def apply_performance_schema(outcome: str):
    """A Performance Schema change that restarts, keeps the state, or fails to restart and rolls back."""

    def set_performance_schema(value, *, restart_executor) -> bool:
        if outcome == "unchanged":
            return False

        def restart() -> None:
            if outcome == "restart_fails":
                raise DatabaseError("MariaDB did not become healthy within 30s.")

        try:
            restart_executor(restart)
        except DatabaseError as error:
            print("rollback")
            raise DatabaseError("Could not apply the Performance Schema change.") from error
        return True

    return set_performance_schema


@pytest.mark.parametrize(
    ("outcome", "lines"),
    [
        (
            "restarts",
            [
                "STEP configure Enabling Performance Schema",
                "STEP restart,lucide-refresh-cw Restarting MariaDB",
                "STEP done ",
            ],
        ),
        ("unchanged", ["STEP configure Enabling Performance Schema", "STEP done "]),
        (
            "restart_fails",
            [
                "STEP configure Enabling Performance Schema",
                "STEP restart,lucide-refresh-cw Restarting MariaDB",
                "STEP-FAILED restart",
                "rollback",
                "STEP-FAILED configure",
                "Error: Could not apply the Performance Schema change.",
            ],
        ),
    ],
)
def test_performance_schema_task_shows_the_restart_as_its_own_step(
    tmp_path: Path,
    outcome: str,
    lines: list[str],
    capsys,
) -> None:
    actions = Mock()
    actions.set_performance_schema.side_effect = apply_performance_schema(outcome)
    task = SetPerformanceSchemaTask(bench=make_host_bench(tmp_path), bench_root=tmp_path, state="enabled")

    with patch(QUICK_ACTIONS, return_value=actions):
        try:
            run_task(task)
        except DatabaseError:
            assert outcome == "restart_fails"

    output = capsys.readouterr().out.splitlines()
    assert [re.sub(r",\d+\.\d+", "", line) for line in output] == lines


def test_performance_schema_task_rejects_invalid_state_before_action(
    tmp_path: Path,
) -> None:
    actions = Mock()
    task = SetPerformanceSchemaTask(
        bench=make_host_bench(tmp_path),
        bench_root=tmp_path,
        state="truthy",
    )

    with (
        patch(QUICK_ACTIONS, return_value=actions),
        pytest.raises(DatabaseError, match="must be 'enabled' or 'disabled'"),
    ):
        task.run()

    actions.set_performance_schema.assert_not_called()


@pytest.mark.parametrize(
    ("task_type", "field", "value", "method"),
    [
        (SetInnoDBBufferPoolSizeTask, "size_mb", 256, "set_innodb_buffer_pool_size"),
        (SetMaxDatabaseConnectionsTask, "max_connections", 40, "set_max_connections"),
    ],
)
def test_sizing_tasks_revalidate_and_run_quick_action(
    tmp_path: Path,
    task_type,
    field: str,
    value: int,
    method: str,
) -> None:
    actions = Mock()
    getattr(actions, method).return_value = False
    task = task_type(bench=make_host_bench(tmp_path), bench_root=tmp_path, **{field: value})

    with patch(QUICK_ACTIONS, return_value=actions):
        task.run()

    getattr(actions, method).assert_called_once_with(value)


@pytest.mark.parametrize(
    ("task_type", "field"),
    [
        (SetInnoDBBufferPoolSizeTask, "size_mb"),
        (SetMaxDatabaseConnectionsTask, "max_connections"),
    ],
)
def test_sizing_tasks_reject_non_integer_before_action(
    tmp_path: Path,
    task_type,
    field: str,
) -> None:
    actions = Mock()
    task = task_type(bench=make_host_bench(tmp_path), bench_root=tmp_path, **{field: True})

    with (
        patch(QUICK_ACTIONS, return_value=actions),
        pytest.raises(DatabaseError, match="whole number"),
    ):
        task.run()

    actions.set_innodb_buffer_pool_size.assert_not_called()
    actions.set_max_connections.assert_not_called()


def test_memory_share_task_saves_the_share_for_every_bench_in_the_benches_directory(tmp_path: Path) -> None:
    bench = make_bench(tmp_path / "current")
    task = SetMariaDBMemoryShareTask(bench=bench, bench_root=bench.path, memory_share=0.6)

    with patch(QUICK_ACTIONS) as quick_actions:
        task.run()

    quick_actions.assert_called_once_with(bench.config)
    quick_actions.return_value.set_memory_share.assert_called_once_with(0.6, tmp_path)
