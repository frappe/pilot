from unittest.mock import MagicMock, patch

import pytest

from pilot.commands.runtime.update import UpdateCommand
from pilot.core.bench.migration.state import get_state
from pilot.exceptions import BenchError


@pytest.fixture
def worker():
    with patch("pilot.managers.task.TaskWorkerControl") as control:
        control.return_value.is_stopped = False
        yield control.return_value


def _app(name: str, has_update: bool) -> MagicMock:
    app = MagicMock(has_update=has_update)
    app.config.name = name
    return app


def _operation(state: str, actions: tuple[str, ...] = ()) -> MagicMock:
    return MagicMock(
        id="op-1",
        state=get_state(state),
        is_resolved=get_state(state).is_terminal,
        available_actions=list(actions),
        diagnosis={"message": "boom", "patch": None},
        failed_site=None,
        pending_action=None,
        **{"get_task_status.return_value": None},
    )


def _bench(*final_operations: MagicMock) -> MagicMock:
    bench = MagicMock()
    bench.config.name = "main"
    bench.config.production.enabled = True
    bench.migrations.current.return_value = None
    bench.apps.return_value = [_app("frappe", True), _app("hrms", False), _app("crm", True)]
    bench.migrations.create_update.return_value.id = "op-1"
    bench.migrations.follow.side_effect = list(final_operations)
    return bench


def test_update_starts_migration_for_apps_with_updates(worker) -> None:
    bench = _bench(_operation("completed"))

    UpdateCommand(bench=bench).run()

    bench.migrations.create_update.assert_called_once_with({"frappe", "crm"}, with_safeguards=True)
    bench.migrations.create_update.return_value.begin.assert_called_once_with()


def test_update_passes_selected_apps_and_safeguards(worker) -> None:
    bench = _bench(_operation("completed"))

    UpdateCommand(bench=bench, apps=["crm"], disable_safeguards=True).run()

    bench.migrations.create_update.assert_called_once_with({"crm"}, with_safeguards=False)


@pytest.mark.parametrize("apps", [["hrms"], ["typo"], []])
def test_update_rejects_apps_without_a_pending_update(worker, apps: list[str]) -> None:
    bench = _bench()

    with pytest.raises(BenchError):
        UpdateCommand(bench=bench, apps=apps).run()

    bench.migrations.create_update.assert_not_called()


def test_update_does_nothing_when_bench_is_up_to_date(worker) -> None:
    bench = _bench()
    bench.apps.return_value = [_app("frappe", False)]

    UpdateCommand(bench=bench).run()

    bench.migrations.create_update.assert_not_called()


def test_update_refuses_while_a_migration_is_unresolved(worker) -> None:
    bench = _bench()
    bench.migrations.current.return_value = _operation("needs_attention", ("retry",))

    with pytest.raises(BenchError, match="pilot -b main migration retry"):
        UpdateCommand(bench=bench).run()


def test_update_refuses_when_task_worker_is_stopped(worker) -> None:
    worker.is_stopped = True

    with pytest.raises(BenchError, match="pilot tasks start"):
        UpdateCommand(bench=_bench()).run()


def test_update_refuses_on_a_development_bench_without_admin(worker) -> None:
    bench = _bench()
    bench.config.production.enabled = False

    with (
        patch("pilot.managers.processes.local.ProcessManager.detect_running") as detect,
        pytest.raises(BenchError, match="pilot start"),
    ):
        detect.return_value.is_admin_running.return_value = False
        UpdateCommand(bench=bench).run()


def test_update_prints_recovery_commands_when_it_needs_attention(worker) -> None:
    bench = _bench(_operation("needs_attention", ("retry", "dismiss")))

    with pytest.raises(BenchError, match="pilot -b main migration dismiss"):
        UpdateCommand(bench=bench).run()


def test_interactive_update_needs_a_terminal(worker) -> None:
    with patch("sys.stdin.isatty", return_value=False), pytest.raises(BenchError, match="terminal"):
        UpdateCommand(bench=_bench(), interactive=True).run()


def test_interactive_update_runs_the_picked_action(worker) -> None:
    paused = _operation("needs_attention", ("retry", "dismiss"))
    bench = _bench(paused, _operation("completed"))
    bench.migrations.get.return_value = paused

    with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="1"):
        UpdateCommand(bench=bench, interactive=True).run()

    paused.queue_retry.assert_called_once_with()


def test_interactive_update_asks_again_when_the_migration_changed(worker) -> None:
    paused = _operation("needs_attention", ("retry",))
    bench = _bench(paused, _operation("completed"))
    bench.migrations.get.return_value = _operation("needs_attention", ("retry",))

    with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="1"):
        UpdateCommand(bench=bench, interactive=True).run()

    paused.queue_retry.assert_not_called()
    assert bench.migrations.follow.call_count == 2


@pytest.mark.parametrize("answer", [{"return_value": "q"}, {"side_effect": EOFError}])
def test_interactive_update_quit_ends_the_whole_run(worker, answer: dict) -> None:
    paused = _operation("needs_attention", ("retry",))
    bench = _bench(paused)

    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("builtins.input", **answer),
        pytest.raises(SystemExit, match="paused"),
    ):
        UpdateCommand(bench=bench, interactive=True).run()

    paused.queue_retry.assert_not_called()


def test_interactive_update_checks_the_worker_before_an_action(worker) -> None:
    paused = _operation("needs_attention", ("retry",))
    bench = _bench(paused)
    bench.migrations.get.return_value = paused

    def stop_worker(prompt: str) -> str:
        worker.is_stopped = True
        return "1"

    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("builtins.input", side_effect=stop_worker),
        pytest.raises(BenchError, match="pilot tasks start"),
    ):
        UpdateCommand(bench=bench, interactive=True).run()

    paused.queue_retry.assert_not_called()
