from unittest.mock import MagicMock, patch

import pytest

from pilot.commands.runtime.update import UpdateCommand
from pilot.core.bench.migration.state import get_state
from pilot.exceptions import BenchError


@pytest.fixture(autouse=True)
def no_sleep():
    with patch("pilot.commands.runtime.update.time.sleep"):
        yield


@pytest.fixture
def worker():
    with patch("pilot.managers.task.TaskWorkerControl") as control:
        control.return_value.is_stopped = False
        yield control.return_value


def _app(name: str, has_update: bool) -> MagicMock:
    app = MagicMock(has_update=has_update)
    app.config.name = name
    return app


def _bench(*states: str) -> MagicMock:
    bench = MagicMock()
    bench.config.production.enabled = True
    bench.migrations.current.return_value = None
    bench.apps.return_value = [_app("frappe", True), _app("hrms", False), _app("crm", True)]
    bench.migrations.create_update.return_value.id = "op-1"
    bench.migrations.get.side_effect = [
        MagicMock(state=get_state(state), is_resolved=get_state(state).is_terminal) for state in states
    ]
    return bench


def test_update_starts_migration_for_apps_with_updates(worker) -> None:
    bench = _bench("updating", "completed")

    UpdateCommand(bench=bench).run()

    bench.migrations.create_update.assert_called_once_with({"frappe", "crm"}, with_safeguards=True)
    bench.migrations.create_update.return_value.begin.assert_called_once_with()


def test_update_passes_selected_apps_and_safeguards(worker) -> None:
    bench = _bench("completed")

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
    bench.migrations.current.return_value = MagicMock(id="op-0", state=get_state("needs_attention"))

    with pytest.raises(BenchError, match="op-0"):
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


def test_update_fails_when_migration_needs_attention(worker) -> None:
    bench = _bench("migrating", "needs_attention", "needs_attention")

    with pytest.raises(BenchError, match="Needs attention"):
        UpdateCommand(bench=bench).run()


def test_update_keeps_following_through_an_automatic_revert(worker) -> None:
    bench = _bench("updating", "needs_attention", "reverting_apps", "reverting_apps", "reverted")

    with pytest.raises(BenchError, match="Reverted"):
        UpdateCommand(bench=bench).run()
