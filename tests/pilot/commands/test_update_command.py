from unittest.mock import MagicMock, patch

import pytest

from pilot.commands.runtime.update import UpdateCommand
from pilot.core.bench.migration.state import get_state
from pilot.exceptions import BenchError


def _app(name: str, has_update: bool) -> MagicMock:
    app = MagicMock(is_cloned=True, has_update=has_update)
    app.config.name = name
    return app


def _bench(*states: str) -> MagicMock:
    bench = MagicMock()
    bench.apps.return_value = [_app("frappe", True), _app("hrms", False), _app("crm", True)]
    operation = bench.migrations.create_update.return_value
    operation.id = "op-1"
    bench.migrations.get.side_effect = [
        MagicMock(state=get_state(state), is_resolved=get_state(state).is_terminal) for state in states
    ]
    return bench


def test_update_starts_migration_for_apps_with_updates() -> None:
    bench = _bench("updating", "completed")

    with patch("pilot.commands.runtime.update.time.sleep"):
        UpdateCommand(bench=bench).run()

    bench.migrations.create_update.assert_called_once_with({"frappe", "crm"}, with_safeguards=True)
    bench.migrations.create_update.return_value.begin.assert_called_once_with()


def test_update_passes_selected_apps_and_safeguards() -> None:
    bench = _bench("completed")

    UpdateCommand(bench=bench, apps=["hrms"], disable_safeguards=True).run()

    bench.migrations.create_update.assert_called_once_with({"hrms"}, with_safeguards=False)


def test_update_does_nothing_when_bench_is_up_to_date() -> None:
    bench = MagicMock()
    bench.apps.return_value = [_app("frappe", False)]

    UpdateCommand(bench=bench).run()

    bench.migrations.create_update.assert_not_called()


def test_update_fails_when_migration_needs_attention() -> None:
    bench = _bench("updating", "needs_attention")

    with (
        patch("pilot.commands.runtime.update.time.sleep"),
        pytest.raises(BenchError, match="Needs attention"),
    ):
        UpdateCommand(bench=bench).run()
