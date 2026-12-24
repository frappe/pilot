"""Tests for the order of an online update and what a failure leaves behind."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from pilot.core.bench import Bench
from pilot.core.bench.online_update import MaintenanceRequiredError, OnlineUpdate
from pilot.core.bench.online_update_record import OnlineUpdateRecord, UpdatePhase, online_update_lock
from pilot.core.bench.release_check import BrokenReleaseError
from pilot.exceptions import (
    BenchError,
    CommandError,
    OnlineUpdateActiveError,
)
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
    sites = [SimpleNamespace(config=SimpleNamespace(name="a.localhost"), backups=backups)]
    monkeypatch.setattr(Bench, "apps", lambda self: [app])
    monkeypatch.setattr(Bench, "sites", lambda self: sites)
    monkeypatch.setattr("pilot.core.bench.processes.BenchProcesses.get_app_definitions", lambda self: [])
    for name in ("update_apps", "reinstall_apps", "rebuild_assets"):
        monkeypatch.setattr(Bench, f"_{name}", lambda self, *args, name=name, **kwargs: steps.append(name))

    update = OnlineUpdate(make_bench(tmp_path), on_progress=lambda message: None)
    update.retry_seconds = 0
    update.stop_seconds = 0
    monkeypatch.delenv(update.marker, raising=False)
    monkeypatch.setenv(update.marker, "")  # restored after the test
    update.standby = MagicMock(has_taken_over=True, is_in_charge=True)
    update.checker = MagicMock()
    update.checker.watch.side_effect = lambda *args: steps.append("watch")
    for name in ("create", "take_over", "hand_back", "remove"):
        getattr(update.standby, name).side_effect = lambda name=name, **kwargs: steps.append(name)
    monkeypatch.setattr(update, "check_bench", lambda: None)
    monkeypatch.setattr(update, "restart_other_processes", lambda: steps.append("restart_other_processes"))
    monkeypatch.setattr(update, "run_step", lambda site, step: steps.append(step) or DONE)
    update.sites = sites  # type: ignore[attr-defined]
    update.app = app  # type: ignore[attr-defined]
    update.backups = backups  # type: ignore[attr-defined]
    return update


def test_the_new_code_serves_only_after_every_site_expanded(update: OnlineUpdate, steps: list[str]) -> None:
    update.run()

    assert steps == [
        *STEPS_BEFORE_SWITCH,
        "hand_back",
        "watch",
        "remove",
        "restart_other_processes",
        "finish",
    ]


def test_a_task_shows_each_part_as_a_step(update: OnlineUpdate) -> None:
    keys: list[str] = []
    update.start_step = lambda key, label: keys.append(key)

    update.run()

    assert keys == ["check", "standby", "update", "backup", "expand", "switch", "finish"]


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


def test_a_failure_after_the_switch_keeps_the_new_code(
    update: OnlineUpdate, steps: list[str], monkeypatch
) -> None:
    def fail(site, step):
        if step == "finish":
            raise CommandError("finish failed")
        return DONE

    monkeypatch.setattr(update, "run_step", fail)

    with pytest.raises(BenchError):
        update.run()

    assert not any(step.startswith("return_to") for step in steps)


def test_one_site_that_fails_to_finish_does_not_stop_the_others(
    update: OnlineUpdate, steps: list[str], monkeypatch
) -> None:
    raised = MagicMock()
    monkeypatch.setattr("pilot.core.notification.events.raise_event", raised)
    names = ("a.localhost", "b.localhost", "c.localhost")
    update.sites[:] = [  # type: ignore[attr-defined]
        SimpleNamespace(config=SimpleNamespace(name=name), backups=update.backups)  # type: ignore[attr-defined]
        for name in names
    ]

    def run_step(site, step):
        if step == "finish":
            steps.append(f"finish {site.config.name}")
            if site.config.name == "a.localhost":
                raise CommandError("boom")
        return DONE

    monkeypatch.setattr(update, "run_step", run_step)

    with pytest.raises(BenchError, match=r"failed for a\.localhost\.$"):
        update.run()

    assert steps[-3:] == [f"finish {name}" for name in names]
    assert "online-update --recover" in raised.call_args.kwargs["message"]
    # The release that fixes the failure must be able to get in.
    update.bench.ensure_no_online_update()

    steps.clear()
    monkeypatch.setattr(update, "run_step", lambda site, step: steps.append(step) or DONE)
    update.recover()

    assert steps[-3:] == ["finish"] * 3
    assert OnlineUpdateRecord.load(update.bench.path) is None


def test_a_refused_update_keeps_the_steps_an_earlier_one_did_not_finish(
    update: OnlineUpdate, monkeypatch
) -> None:
    OnlineUpdateRecord(update.record.path, release="r0", phase=UpdatePhase.UNFINISHED).save()
    monkeypatch.setattr(update, "run_step", lambda site, step: {"status": "maintenance", "reasons": ["x"]})

    with pytest.raises(MaintenanceRequiredError):
        update.run()

    record = OnlineUpdateRecord.load(update.bench.path)
    assert record is not None and record.phase is UpdatePhase.UNFINISHED


@pytest.mark.parametrize(
    ("crash_at", "phase", "recovery"),
    [
        ("create", UpdatePhase.COPYING, ["hand_back", "remove"]),
        (
            "rebuild_assets",
            UpdatePhase.UPDATING,
            ["clear", "return_to develop old", "reinstall_apps", "rebuild_assets", "hand_back", "remove"],
        ),
        (
            "hand_back",
            UpdatePhase.SWITCHING,
            ["hand_back", "watch", "remove", "restart_other_processes", "finish"],
        ),
        ("finish", UpdatePhase.FINISHING, ["remove", "restart_other_processes", "finish"]),
    ],
)
def test_an_interrupted_update_is_undone_before_the_switch_and_completed_after_it(
    update: OnlineUpdate,
    steps: list[str],
    monkeypatch,
    crash_at: str,
    phase: UpdatePhase,
    recovery: list[str],
) -> None:
    update.app.clear_interrupted_checkout.side_effect = lambda: steps.append("clear")  # type: ignore[attr-defined]
    saved = _crash(update, steps, monkeypatch, crash_at)
    assert saved["phase"] == phase

    with pytest.raises(OnlineUpdateActiveError, match="--recover"):
        update.bench.ensure_no_online_update()

    steps.clear()
    raised = MagicMock()
    monkeypatch.setattr("pilot.core.notification.events.raise_event", raised)
    update.recover()

    assert steps == recovery
    assert OnlineUpdateRecord.load(update.bench.path) is None
    assert raised.call_args.kwargs["event"] == "online_update_recovered"
    assert ("complete" in raised.call_args.kwargs["message"]) == ("finish" in recovery)


def _crash(update: OnlineUpdate, steps: list[str], monkeypatch, step: str) -> dict:
    """Run the update, then put back the record as it was when `step` began: what a power cut leaves."""
    seen = {}

    class Recorder(list):
        def append(self, item):
            if item == step:
                seen.setdefault("record", update.record.path.read_text())
            super().append(item)

    recorder = Recorder()
    with monkeypatch.context() as patched:
        for name in ("create", "hand_back"):
            patched.setattr(
                getattr(update.standby, name),
                "side_effect",
                lambda name=name, **kwargs: recorder.append(name),
            )
        patched.setattr(Bench, "_rebuild_assets", lambda self, *args, **kwargs: recorder.append("rebuild_assets"))
        patched.setattr(update, "run_step", lambda site, name: recorder.append(name) or DONE)
        update.run()
    update.record.path.write_text(seen["record"])
    return json.loads(seen["record"])


@pytest.mark.parametrize("is_recovery", [False, True])
def test_a_release_that_fails_under_users_goes_back_to_the_standby(
    update: OnlineUpdate, steps: list[str], is_recovery: bool
) -> None:
    def fail(*args):
        update.app.installed_hash = "new"  # type: ignore[attr-defined]
        update.standby.is_in_charge = False
        steps.append("watch")
        raise BrokenReleaseError("login fails")

    update.checker.watch.side_effect = fail
    if is_recovery:
        update.start_record()
        update.record.move_to(UpdatePhase.SWITCHING)

    with pytest.raises(BrokenReleaseError):
        update.recover() if is_recovery else update.run()

    # The code changes only once the standby serves again.
    after = steps[steps.index("watch") + 1 :]
    assert after[:3] == ["take_over", "return_to develop old", "reinstall_apps"]
    assert after[-2:] == ["hand_back", "remove"]
    assert "finish" not in steps
    assert OnlineUpdateRecord.load(update.bench.path) is None


def test_the_watch_starts_where_the_log_ended_at_the_first_switch(update: OnlineUpdate) -> None:
    """A recovery must not count what already failed as the way things were before."""
    update.checker.log_size = 10
    update.check_release()
    update.checker.log_size = 99
    update.check_release()

    record = OnlineUpdateRecord.load(update.bench.path)
    assert record is not None and record.switched_at == 10


def test_recovery_stops_what_the_interrupted_update_left_running(update: OnlineUpdate, monkeypatch) -> None:
    record = OnlineUpdateRecord(update.record.path, release="r1")
    record.save()
    leftover = subprocess.Popen(["sleep", "60"], env={**os.environ, update.marker: "r1"})
    other = subprocess.Popen(["sleep", "60"], env={**os.environ, update.marker: "r2"})
    try:
        update.recover()
        assert leftover.wait(timeout=5) < 0
        assert other.poll() is None
    finally:
        leftover.kill()
        other.kill()
        other.wait()


def test_nothing_to_recover_says_so(update: OnlineUpdate) -> None:
    with pytest.raises(BenchError, match="no online update to recover"):
        update.recover()


def test_an_active_task_stops_the_update_before_it_changes_anything(
    update: OnlineUpdate, steps: list[str], monkeypatch
) -> None:
    task = SimpleNamespace(task_id="t1", command="install-app", status=SimpleNamespace(is_active=True))
    monkeypatch.setattr("pilot.managers.task.TaskReader.list_tasks", lambda self, **kwargs: [task])

    with pytest.raises(BenchError, match="Wait for the task install-app"):
        update.run()

    assert "create" not in steps
    assert OnlineUpdateRecord.load(update.bench.path) is None


def test_two_updates_do_not_run_at_once(update: OnlineUpdate) -> None:
    with online_update_lock(update.bench.path), pytest.raises(OnlineUpdateActiveError, match="is running"):
        update.run()


def test_a_release_can_add_and_drop_app_processes(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Bench, "apps", lambda self: [])
    update = OnlineUpdate(make_bench(tmp_path), on_progress=lambda message: None)
    calls = MagicMock()
    new = SimpleNamespace(name="suite-sync", app="suite")
    update.standby = MagicMock()
    update.standby.manager = calls.manager
    calls.manager.process_definitions = [SimpleNamespace(name="web", app=None), new]
    calls.manager._is_realtime_stale.return_value = False
    monkeypatch.setattr("pilot.core.bench.processes.BenchProcesses.apply", lambda self: calls.apply())

    update.restart_other_processes()

    # A process whose unit is not installed yet cannot restart.
    names = [call[0] for call in calls.mock_calls]
    assert names.index("apply") < names.index("manager.restart_processes")
    calls.manager.restart_processes.assert_called_once_with([new])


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
    assert run.call_args.kwargs["env"]["FRAPPE_RELEASE"] == update.record.release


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
    monkeypatch.setattr(update, "ensure_room", lambda: None)

    if is_supported:
        update.check_bench()
    else:
        with pytest.raises(BenchError, match="Framework is too old"):
            update.check_bench()
