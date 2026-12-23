"""Tests for the standby copy that serves a bench during an online update."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from pilot.config.common_site_config import read_common_site_config
from pilot.core.bench import Bench
from pilot.exceptions import BenchError
from pilot.managers.gunicorn import GunicornManager
from pilot.managers.processes.systemd import SystemdProcessManager
from pilot.managers.standby import Standby
from tests.pilot.managers.test_managers_extra import make_bench


@pytest.fixture
def bench(tmp_path: Path, monkeypatch) -> Bench:
    bench = make_bench(tmp_path)
    bench.config.production.enabled = True
    bench.config.production.process_manager = "systemd"
    bench.create_directories()
    (bench.sites_path / "common_site_config.json").write_text("{}")
    app = bench.apps_path / "frappe"
    for folder in (app / "frappe", app / ".git", app / "node_modules"):
        folder.mkdir(parents=True)
    (app / "frappe" / "__init__.py").write_text("old = True")
    packages = bench.env_path / "lib" / "python3.14" / "site-packages"
    packages.mkdir(parents=True)
    (packages / "_frappe.pth").write_text(f"{app}\n")
    (packages / "library.pth").write_text("/elsewhere\n")
    monkeypatch.setattr(Standby, "systemctl", lambda self, *args, timeout=None: None)
    user_units = tmp_path / "user-units"
    user_units.mkdir()
    monkeypatch.setattr("pilot.managers.systemd_user.user_unit_dir", lambda: user_units)
    return bench


def test_the_standby_keeps_the_old_code_when_the_bench_changes(bench: Bench) -> None:
    standby = Standby(bench)
    standby.create()

    (bench.apps_path / "frappe" / "frappe" / "__init__.py").write_text("new = True")

    copied = standby.path / "apps" / "frappe"
    assert (copied / "frappe" / "__init__.py").read_text() == "old = True"
    assert not (copied / ".git").exists()
    assert (copied / "node_modules").is_symlink()


def test_the_standby_environment_imports_the_copied_apps(bench: Bench) -> None:
    standby = Standby(bench)
    standby.create()

    link = Path("lib/python3.14/site-packages/_frappe.pth")
    assert (standby.path / "env" / link).read_text() == f"{standby.path}/apps/frappe\n"
    # The two files were hard links; the bench's own must not change.
    assert (bench.env_path / link).read_text() == f"{bench.apps_path}/frappe\n"


def test_both_copies_use_the_same_queues(bench: Bench) -> None:
    Standby(bench).create()

    expected = str(bench.path.resolve()).strip("/").replace("/", "-")
    assert read_common_site_config(bench.sites_path)["bench_id"] == expected


def test_the_standby_web_process_has_its_own_port_and_cache(bench: Bench) -> None:
    definitions = {definition.name: definition for definition in Standby(bench).get_definitions(8111)}

    web = definitions["standby-web"]
    assert web.argv[:5] == [
        str(bench.path / "standby" / "env" / "bin" / "python"),
        "-m",
        "gunicorn",
        "-b",
        "127.0.0.1:8111",
    ]
    assert web.env["FRAPPE_RELEASE"]
    assert web.listen_address is None
    assert all(name.startswith("standby-w") for name in definitions)


def test_a_lite_bench_gets_its_jobs_in_a_separate_process(bench: Bench, monkeypatch) -> None:
    """Old workers must stop before the new release takes requests; one process could not do that."""
    monkeypatch.setattr(Bench, "is_lite_mode", True)
    standby = Standby(bench)

    definitions = {definition.name: definition for definition in standby.get_definitions(8111)}

    web = definitions["standby-web"].argv
    assert web[1:3] == ["-m", "frappe.runner"]
    assert web.index("--port=8111") > web.index(f"--port={bench.config.http_port}")
    assert {"--job-threads=0", "--restart-after-requests=0", "--restart-idle-seconds=0"} <= set(web)
    assert any(name.startswith("standby-worker_pool") for name in definitions)
    assert standby.main_worker_units == []


def test_nginx_follows_the_standby_only_while_it_serves(bench: Bench) -> None:
    standby = Standby(bench)
    standby.create()
    main = f"127.0.0.1:{bench.config.http_port}"
    assert GunicornManager(bench).upstream_server == main

    standby.address_file.write_text("127.0.0.1:8111\n")
    assert GunicornManager(bench).upstream_server == "127.0.0.1:8111"

    standby.remove()
    assert GunicornManager(bench).upstream_server == main


def test_a_leftover_standby_is_not_overwritten(bench: Bench) -> None:
    Standby(bench).create()

    with pytest.raises(BenchError, match="did not finish"):
        Standby(bench).create()


def test_a_reboot_does_not_start_the_units_the_standby_replaces(bench: Bench, monkeypatch) -> None:
    monkeypatch.setattr("pilot.managers.standby.wait_until_serving", lambda *args: None)
    monkeypatch.setattr(Standby, "switch_nginx", lambda self: None)
    monkeypatch.setattr(Bench, "clear_cache", lambda self: None)
    standby = Standby(bench)
    standby.create()
    standby.take_over()

    drop_ins = list(standby.manager.user_unit_dir.glob("*.d/online-update.conf"))
    assert {path.parent.name.removesuffix(".d") for path in drop_ins} == set(standby.main_worker_units)
    assert drop_ins[0].read_text() == f"[Unit]\nConditionPathExists=!{standby.hold_file}\n"
    assert standby.hold_file.exists()

    standby.hand_back()
    assert not standby.hold_file.exists()

    standby.remove()
    assert not list(standby.manager.user_unit_dir.iterdir())


def test_a_hand_back_that_was_cut_short_runs_again(bench: Bench, monkeypatch) -> None:
    """nginx may still point at the standby, so it must not go before the bench serves."""
    monkeypatch.setattr("pilot.managers.standby.wait_until_serving", lambda *args: None)
    monkeypatch.setattr(Bench, "clear_cache", lambda self: None)
    reload = MagicMock(side_effect=[None, KeyboardInterrupt, None])
    monkeypatch.setattr(Standby, "switch_nginx", lambda self: reload())
    standby = Standby(bench)
    standby.create()
    assert not standby.has_taken_over
    standby.take_over()

    with pytest.raises(KeyboardInterrupt):
        standby.hand_back()

    assert standby.has_taken_over
    assert not standby.upstream_server
    standby.hand_back()


def test_requests_stay_on_the_standby_when_the_new_release_fails_its_check(bench: Bench, monkeypatch) -> None:
    monkeypatch.setattr("pilot.managers.standby.wait_until_serving", lambda *args: None)
    monkeypatch.setattr(Bench, "clear_cache", lambda self: None)
    monkeypatch.setattr(Standby, "switch_nginx", lambda self: None)
    standby = Standby(bench)
    standby.create()
    standby.take_over()

    with pytest.raises(BenchError):
        standby.hand_back(before_switch=MagicMock(side_effect=BenchError("broken")))

    assert standby.upstream_server
    assert not standby.is_in_charge
    standby.take_over()
    assert standby.is_in_charge


@pytest.fixture
def sandboxed(bench: Bench, monkeypatch) -> Bench:
    monkeypatch.setattr("pilot.managers.processes.systemd.get_sandbox_error", lambda properties: "")
    monkeypatch.setattr("pilot.managers.standby.wait_until_serving", lambda *args: None)
    monkeypatch.setattr(SystemdProcessManager, "get_python_error", lambda self: "")
    monkeypatch.setattr(Bench, "clear_cache", lambda self: None)
    monkeypatch.setattr(Standby, "switch_nginx", lambda self: None)
    bench.config.production.sandbox = True
    return bench


def _declare_sandbox_paths(monkeypatch, path: str) -> None:
    monkeypatch.setattr(SystemdProcessManager, "get_sandbox_paths", lambda self: ((path,), ()))


def _read_units(manager: SystemdProcessManager) -> dict[str, str]:
    return {path.name: path.read_text() for path in manager.systemd_conf_dir.glob("*.service")}


@pytest.mark.parametrize("is_lite", [False, True])
def test_each_release_runs_with_the_sandbox_paths_its_apps_declare(
    sandboxed: Bench, monkeypatch, is_lite: bool
) -> None:
    monkeypatch.setattr(Bench, "is_lite_mode", is_lite)
    standby = Standby(sandboxed)
    _declare_sandbox_paths(monkeypatch, "/home/old")
    standby.manager.write_config()
    before = _read_units(standby.manager)
    standby.create()
    standby.take_over()

    _declare_sandbox_paths(monkeypatch, "/home/new")
    standby.hand_back()

    after = _read_units(standby.manager)
    changed = {name for name in before if after[name] != before[name]}
    assert changed == {name for name in before if name.endswith("-web.service") or "-worker" in name}
    assert all("-/home/new" in after[name] and "-/home/old" not in after[name] for name in changed)
    assert all("-/home/old" in unit.read_text() for unit in standby.units_path.iterdir())

    # A release that turns out broken goes back to the sandbox it had.
    standby.take_over()
    _declare_sandbox_paths(monkeypatch, "/home/old")
    standby.hand_back()
    assert _read_units(standby.manager) == before


def test_a_half_made_standby_can_go(bench: Bench, monkeypatch) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(Standby, "systemctl", lambda self, *args, timeout=None: calls.append(args))
    standby = Standby(bench)
    standby.path.mkdir()

    standby.remove()
    standby.remove()

    assert calls == [("daemon-reload",)]
    assert not standby.path.exists()


def test_the_estimate_counts_only_what_is_copied(bench: Bench) -> None:
    app = bench.apps_path / "frappe"
    before = Standby(bench).estimated_size
    for folder in (app / ".git", app / "node_modules"):
        (folder / "large").write_bytes(b"x" * 2 * 1024**2)
    assert Standby(bench).estimated_size == before

    (app / "frappe" / "large").write_bytes(b"x" * 2 * 1024**2)
    assert Standby(bench).estimated_size >= before + 2 * 1024**2
