"""Tests for the order of an online update and what a failure leaves behind."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from pilot.core.bench import Bench
from pilot.core.bench.online_update import MaintenanceRequiredError, OnlineUpdate
from pilot.exceptions import BenchError, CommandError, InsufficientDiskSpaceError
from tests.pilot.managers.test_managers_extra import make_bench

DONE = {"status": "done", "reasons": []}
STEPS_BEFORE_SWITCH = [
    "create",
    "take_over",
    "update_apps",
    "reinstall_apps",
    "plan",
    "rebuild_assets",
    "backup",
    "expand",
]


@pytest.fixture
def steps() -> list[str]:
    return []


@pytest.fixture
def update(tmp_path: Path, steps: list[str], monkeypatch) -> OnlineUpdate:
    app = MagicMock(is_linked=False, installed_hash="old")
    app.config.name, app.config.branch = "suite", "develop"
    app.return_to.side_effect = lambda branch, sha: steps.append(f"return_to {branch} {sha}")
    backups = MagicMock(is_streaming_supported=False, estimated_database_size=0)
    backups.take_before_update.side_effect = lambda env: steps.append("backup")
    site = SimpleNamespace(config=SimpleNamespace(name="a.localhost"), backups=backups)
    monkeypatch.setattr(Bench, "apps", lambda self: [app])
    monkeypatch.setattr(Bench, "sites", lambda self: [site])
    for name in ("update_apps", "reinstall_apps", "rebuild_assets"):
        monkeypatch.setattr(Bench, f"_{name}", lambda self, *args, name=name: steps.append(name))

    update = OnlineUpdate(make_bench(tmp_path), on_progress=lambda message: None)
    update.retry_seconds = 0
    update.standby = MagicMock(upstream_server="127.0.0.1:8111")
    for name in ("create", "take_over", "hand_back", "remove"):
        getattr(update.standby, name).side_effect = lambda name=name: steps.append(name)
    monkeypatch.setattr(update, "check_bench", lambda: None)
    monkeypatch.setattr(update, "restart_other_processes", lambda: steps.append("restart_other_processes"))
    monkeypatch.setattr(update, "run_step", lambda site, step: steps.append(step) or DONE)
    update.app = app  # type: ignore[attr-defined]
    update.backups = backups  # type: ignore[attr-defined]
    return update


def test_the_new_code_serves_only_after_every_site_expanded(update: OnlineUpdate, steps: list[str]) -> None:
    update.run()

    assert steps == [*STEPS_BEFORE_SWITCH, "hand_back", "remove", "restart_other_processes", "finish"]


def test_a_refused_release_puts_the_old_code_back(
    update: OnlineUpdate, steps: list[str], monkeypatch
) -> None:
    def refuse(site, step):
        update.app.installed_hash = "new"  # type: ignore[attr-defined]
        return {"status": "maintenance", "reasons": ["patch x does not declare ONLINE"]}

    monkeypatch.setattr(update, "run_step", refuse)

    with pytest.raises(MaintenanceRequiredError, match="patch x does not declare ONLINE"):
        update.run()

    # Nothing was built yet, so nothing is built again.
    assert steps[4:] == ["return_to develop old", "reinstall_apps", "hand_back", "remove"]


def test_a_failed_backup_puts_the_old_code_back_with_the_database_untouched(
    update: OnlineUpdate, steps: list[str]
) -> None:
    def fail(env):
        update.app.installed_hash = "new"  # type: ignore[attr-defined]
        raise CommandError("mariadb-dump failed")

    update.backups.take_before_update.side_effect = fail  # type: ignore[attr-defined]

    with pytest.raises(CommandError, match="mariadb-dump failed"):
        update.run()

    assert "expand" not in steps
    assert steps[-5:] == ["return_to develop old", "reinstall_apps", "rebuild_assets", "hand_back", "remove"]


def test_only_backups_kept_on_disk_need_room(update: OnlineUpdate) -> None:
    update.backups.estimated_database_size = 10**18  # type: ignore[attr-defined]

    with pytest.raises(InsufficientDiskSpaceError):
        update.ensure_disk_space()

    update.backups.is_streaming_supported = True  # type: ignore[attr-defined]
    update.ensure_disk_space()


def test_a_failure_after_the_switch_keeps_the_new_code(
    update: OnlineUpdate, steps: list[str], monkeypatch
) -> None:
    def fail(site, step):
        if step == "finish":
            raise CommandError("finish failed")
        return DONE

    monkeypatch.setattr(update, "run_step", fail)

    with pytest.raises(CommandError):
        update.run()

    assert not any(step.startswith("return_to") for step in steps)


def test_a_busy_site_is_tried_again(update: OnlineUpdate, monkeypatch) -> None:
    results = iter([{"status": "busy", "reasons": ["tabX"]}, DONE])
    monkeypatch.setattr(update, "run_step", lambda site, step: next(results))

    update.migrate_sites("expand")

    assert next(results, None) is None


def test_a_site_that_stays_busy_fails(update: OnlineUpdate, monkeypatch) -> None:
    monkeypatch.setattr(update, "run_step", lambda site, step: {"status": "busy", "reasons": ["tabX"]})

    with pytest.raises(BenchError, match="stayed busy during expand"):
        update.migrate_sites("expand")


def test_a_step_that_prints_no_result_failed(update: OnlineUpdate, monkeypatch) -> None:
    site = SimpleNamespace(config=SimpleNamespace(name="a.localhost"), _frappe_call=lambda *args: list(args))
    run = MagicMock(return_value=SimpleNamespace(stdout="Traceback\nboom\n"))
    monkeypatch.setattr("pilot.core.bench.online_update.run_command", run)

    with pytest.raises(CommandError):
        OnlineUpdate.run_step(update, site, "expand")

    run.return_value.stdout = f"noise\n{json.dumps(DONE)}\n"
    assert OnlineUpdate.run_step(update, site, "expand") == DONE
    assert run.call_args.kwargs["env"]["FRAPPE_RELEASE"] == update.release


@pytest.mark.parametrize(
    ("source", "is_supported"), [("", False), ('os.environ.get("FRAPPE_RELEASE")', True)]
)
def test_a_framework_that_shares_its_hooks_between_releases_is_refused(
    tmp_path: Path, monkeypatch, source: str, is_supported: bool
) -> None:
    bench = make_bench(tmp_path)
    bench.config.production.enabled = True
    bench.config.production.process_manager = "systemd"
    monkeypatch.setattr(Bench, "apps", lambda self: [])
    module = bench.apps_path / "frappe" / "frappe" / "utils" / "redis_wrapper.py"
    module.parent.mkdir(parents=True)
    module.write_text(source)
    update = OnlineUpdate(bench)
    monkeypatch.setattr(update, "standby", MagicMock())

    if is_supported:
        update.check_bench()
    else:
        with pytest.raises(BenchError, match="Framework is too old"):
            update.check_bench()
