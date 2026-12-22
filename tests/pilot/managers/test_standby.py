"""Tests for the standby copy that serves a bench during an online update."""

from __future__ import annotations

from pathlib import Path

import pytest

from pilot.config.common_site_config import read_common_site_config
from pilot.core.bench import Bench
from pilot.exceptions import BenchError
from pilot.managers.gunicorn import GunicornManager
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
