from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from pilot.core.app.processes import AppProcessError
from pilot.core.bench.production import BenchProduction
from pilot.core.bench.settings import BenchSettings
from pilot.core.bench.settings.payload import SettingsPayload
from pilot.exceptions import CommandError
from tests.pilot.managers.test_managers_extra import make_bench


def test_a_failed_rebuild_still_starts_the_workload(tmp_path: Path) -> None:
    """Stopping the processes first must never leave the sites down."""
    bench = make_bench(tmp_path)
    bench.config.production.enabled = True
    manager = MagicMock()

    with (
        patch("pilot.managers.processes.local.ProcessManager.for_bench", return_value=manager),
        patch.object(type(bench), "write_common_site_config"),
        patch(
            "pilot.core.bench.settings.BenchSettings.regenerate_nginx",
            autospec=True,
            side_effect=CommandError("nginx -t failed"),
        ),
        pytest.raises(CommandError),
    ):
        BenchProduction(bench).rebuild_process_set(on_progress=lambda message: None)

    manager.stop.assert_called_once()
    manager.start_workload.assert_called_once()


@pytest.mark.parametrize(("arguments", "starts"), [({}, True), ({"start": False}, False)])
def test_a_rebuild_starts_the_workload_unless_told_not_to(
    tmp_path: Path, arguments: dict, starts: bool
) -> None:
    bench = make_bench(tmp_path)
    bench.config.production.enabled = True
    manager = MagicMock()

    with (
        patch("pilot.managers.processes.local.ProcessManager.for_bench", return_value=manager),
        patch.object(type(bench), "write_common_site_config"),
        patch("pilot.core.bench.settings.BenchSettings.regenerate_nginx", autospec=True),
    ):
        BenchProduction(bench).rebuild_process_set(on_progress=lambda message: None, **arguments)

    manager.install_config.assert_called_once()
    assert manager.start_workload.called is starts


def test_a_config_that_cannot_build_fails_the_rebuild_before_the_bench_stops(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    bench.config.production.enabled = True
    manager = MagicMock()
    manager.check_config.side_effect = AppProcessError("App 'mail' has a malformed process.")

    with (
        patch("pilot.managers.processes.local.ProcessManager.for_bench", return_value=manager),
        pytest.raises(AppProcessError),
    ):
        BenchProduction(bench).rebuild_process_set(on_progress=lambda message: None)

    manager.stop.assert_not_called()


def test_an_unsupported_lite_flag_change_restarts_nothing(tmp_path: Path) -> None:
    # Without frappe/runner.py the bench runs the classic process set either way.
    bench = make_bench(tmp_path)
    bench.config.lite_mode.enabled = True
    old_restart = SettingsPayload(bench.config).restart_triggers
    bench.config.lite_mode.enabled = False

    with (
        patch("pilot.tasks.switch_lite_mode.SwitchLiteModeTask.queue") as queue,
        patch("pilot.core.bench.settings.BenchSettings.restart_running_workload", autospec=True) as restart,
    ):
        assert BenchSettings(bench).restart_if_needed(old_restart) is False

    queue.assert_not_called()
    restart.assert_not_called()
