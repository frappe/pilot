from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from pilot.exceptions import BenchError
from pilot.internal.patch_state import is_applied
from pilot.managers.environment import AdminEnvManager
from pilot.managers.processes.supervisor import SupervisorProcessManager
from pilot.managers.processes.systemd import SystemdProcessManager
from pilot.patches import run_admin_as_pilot_daemon
from pilot.patches.run_admin_as_pilot_daemon import PATCH_NAME, prepare_admin_environment, run

_TOML = """[bench]
name = "{name}"
python = "3.14"

[production]
enabled = {enabled}
process_manager = "{process_manager}"

[admin]
domain = "{name}.example.com"
"""


class Host:
    """A host with the pilot-monitor service. systemctl records each command; is-active follows `is_active`."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.benches_root = root / "benches"
        self.unit_dir = root / "user_units"
        self.unit_dir.mkdir()
        self.commands: list[list[str]] = []
        self.is_active = True
        self.inactive_units: set[str] = set()
        self.monitor_unit = root / "system" / "monitor" / "pilot-monitor.service"
        self.monitor_unit.parent.mkdir(parents=True)
        self.monitor_unit.write_text("")
        (self.unit_dir / self.monitor_unit.name).symlink_to(self.monitor_unit)

    def add_bench(self, name: str, process_manager: str = "systemd", enabled: bool = True) -> Path:
        bench_dir = self.benches_root / name
        (bench_dir / "config").mkdir(parents=True)
        toml = _TOML.format(name=name, process_manager=process_manager, enabled=str(enabled).lower())
        (bench_dir / "bench.toml").write_text(toml)
        (bench_dir / "config" / "admin-gunicorn.conf.py").write_text("")
        return bench_dir

    def systemctl(self, argv: list[str], **kwargs) -> SimpleNamespace:
        self.commands.append(argv[2:])
        is_down = "is-active" in argv and (not self.is_active or argv[-1] in self.inactive_units)
        return SimpleNamespace(returncode=3 if is_down else 0)

    def take_commands(self) -> list[list[str]]:
        commands, self.commands = self.commands, []
        return commands


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    host = Host(tmp_path)
    monkeypatch.setattr("pilot.core.server.Server.root", tmp_path)
    monkeypatch.setattr("pilot.managers.systemd_user.user_unit_dir", lambda: host.unit_dir)
    monkeypatch.setattr("subprocess.run", host.systemctl)
    monkeypatch.setattr(
        run_admin_as_pilot_daemon, "prepare_admin_environment", lambda: host.commands.append(["prepare"])
    )
    for method in ("write_config", "install_config"):
        monkeypatch.setattr(
            SystemdProcessManager, method, lambda self, method=method: host.commands.append([method])
        )
    monkeypatch.setattr(SystemdProcessManager, "is_configured", lambda self: True)
    return host


@pytest.fixture
def supervisor(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record what the patch asks of a bench's supervisord."""
    calls: list[str] = []
    monkeypatch.setattr(SupervisorProcessManager, "is_configured", lambda self: True)
    monkeypatch.setattr(SupervisorProcessManager, "write_config", lambda self: calls.append("write"))
    monkeypatch.setattr(
        SupervisorProcessManager, "reload_manager_config", lambda self: calls.append("reload")
    )
    return calls


def test_a_systemd_bench_moves_to_the_daemon_once(host: Host) -> None:
    one = host.add_bench("one")

    run(host.benches_root)

    monitor = "pilot-monitor.service"
    assert host.take_commands() == [
        ["prepare"],
        ["is-active", "one-admin.socket"],
        ["write_config"],
        ["install_config"],
        ["is-active", "one-admin.service"],
        ["disable", "--now", monitor],
        ["daemon-reload"],
        ["reset-failed", monitor],
    ]
    assert list(host.unit_dir.iterdir()) == []
    assert not host.monitor_unit.exists()
    assert not (one / "config" / "admin-gunicorn.conf.py").exists()
    assert is_applied(one, PATCH_NAME)

    run(host.benches_root)
    assert host.take_commands() == []


def test_a_unit_that_an_earlier_patch_wrote_still_restarts_the_admin(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    def write_unchanged_config(self: SystemdProcessManager) -> None:
        self.admin_service_changed = self.admin_socket_changed = False

    monkeypatch.setattr(SystemdProcessManager, "write_config", write_unchanged_config)
    monkeypatch.setattr(
        SystemdProcessManager, "restart_admin", lambda self: host.commands.append(["restart_admin"])
    )
    host.add_bench("one")

    run(host.benches_root)

    commands = host.take_commands()
    assert commands[commands.index(["install_config"]) :][:3] == [
        ["install_config"],
        ["restart_admin"],
        ["is-active", "one-admin.service"],
    ]


def test_an_admin_that_does_not_run_fails_the_patch_and_keeps_the_monitor(host: Host) -> None:
    one = host.add_bench("one")
    host.inactive_units = {"one-admin.service"}

    with pytest.raises(BenchError, match=r"one: one-admin.service did not start.*admin.log.error.log"):
        run(host.benches_root)

    assert not is_applied(one, PATCH_NAME)
    assert (host.unit_dir / "pilot-monitor.service").is_symlink()


def test_a_stopped_admin_gets_the_daemon_unit_and_stays_stopped(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        SystemdProcessManager, "link_units", lambda self: host.commands.append(["link_units"])
    )
    one = host.add_bench("one")
    host.is_active = False

    run(host.benches_root)

    commands = host.take_commands()
    assert commands[: commands.index(["disable", "--now", "pilot-monitor.service"])] == [
        ["prepare"],
        ["is-active", "one-admin.socket"],
        ["is-active", "one-admin.service"],
        ["write_config"],
        ["link_units"],
        ["daemon-reload"],
    ]
    assert is_applied(one, PATCH_NAME)
    assert not (one / "config" / "admin-gunicorn.conf.py").exists()


def test_an_admin_that_does_not_run_leaves_the_next_bench_moved(host: Host) -> None:
    first = host.add_bench("aaa")
    second = host.add_bench("bbb")
    host.inactive_units = {"aaa-admin.service"}

    with pytest.raises(BenchError, match=r"aaa: aaa-admin.service did not start") as error:
        run(host.benches_root)

    assert "bbb" not in str(error.value)
    assert ["is-active", "bbb-admin.service"] in host.take_commands()
    assert not is_applied(first, PATCH_NAME)
    assert is_applied(second, PATCH_NAME)
    assert not (second / "config" / "admin-gunicorn.conf.py").exists()
    assert not host.monitor_unit.exists()


def test_an_unreadable_bench_toml_leaves_the_next_bench_moved(host: Host) -> None:
    first = host.add_bench("aaa")
    (first / "bench.toml").write_text("[bench\nname = ")
    second = host.add_bench("bbb")

    with pytest.raises(BenchError, match=r"^Could not move .*\naaa: ") as error:
        run(host.benches_root)

    assert "bbb" not in str(error.value)
    assert not is_applied(first, PATCH_NAME)
    assert is_applied(second, PATCH_NAME)
    assert not host.monitor_unit.exists()
    host.take_commands()

    with pytest.raises(BenchError, match="aaa: "):
        run(host.benches_root)
    assert ["write_config"] not in host.take_commands()


@pytest.mark.parametrize("enabled", [True, False], ids=["in production", "in its setup wizard"])
def test_a_supervisor_bench_gets_the_new_admin_command(
    host: Host, supervisor: list[str], enabled: bool
) -> None:
    bench_dir = host.add_bench("old", process_manager="supervisor", enabled=enabled)

    run(host.benches_root)

    assert supervisor == ["write", "reload"]
    assert not (bench_dir / "config" / "admin-gunicorn.conf.py").exists()
    assert is_applied(bench_dir, PATCH_NAME)


@pytest.mark.parametrize(
    ("process_manager", "enabled"),
    [("", True), ("supervisor", True)],
    ids=["development bench", "unconfigured supervisor bench"],
)
def test_a_bench_without_a_managed_admin_is_only_marked_applied(
    host: Host, monkeypatch: pytest.MonkeyPatch, process_manager: str, enabled: bool
) -> None:
    monkeypatch.setattr(SupervisorProcessManager, "is_configured", lambda self: False)
    bench_dir = host.add_bench("one", process_manager=process_manager, enabled=enabled)

    run(host.benches_root)

    assert ["write_config"] not in host.take_commands()
    assert (bench_dir / "config" / "admin-gunicorn.conf.py").exists()
    assert is_applied(bench_dir, PATCH_NAME)


def test_an_unconfigured_systemd_bench_is_only_marked_applied(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(SystemdProcessManager, "is_configured", lambda self: False)
    bench_dir = host.add_bench("one")

    run(host.benches_root)

    assert ["write_config"] not in host.take_commands()
    assert is_applied(bench_dir, PATCH_NAME)


def test_an_admin_environment_that_cannot_run_the_daemon_changes_nothing(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = host.add_bench("one")

    def fail() -> None:
        raise BenchError("No module named 'uvicorn'")

    monkeypatch.setattr(run_admin_as_pilot_daemon, "prepare_admin_environment", fail)

    with pytest.raises(BenchError):
        run(host.benches_root)

    assert host.take_commands() == []
    assert (host.unit_dir / "pilot-monitor.service").is_symlink()
    assert not is_applied(one, PATCH_NAME)


def test_a_host_without_benches_loses_the_monitor_unit(host: Host) -> None:
    run(host.benches_root)

    assert host.take_commands()[0] == ["disable", "--now", "pilot-monitor.service"]
    assert not host.monitor_unit.exists()


def test_the_admin_environment_must_import_the_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    python = tmp_path / "bin" / "python"
    python.parent.mkdir()
    python.write_text("#!/bin/sh\necho \"No module named 'uvicorn'\" >&2; exit 1\n")
    python.chmod(0o755)
    installs: list[str] = []
    monkeypatch.setattr("pilot.core.server.Server.root", tmp_path)
    monkeypatch.setattr(AdminEnvManager, "python", python)
    monkeypatch.setattr(AdminEnvManager, "ensure", lambda self: installs.append("ensure"))

    with pytest.raises(BenchError, match="No module named 'uvicorn'"):
        prepare_admin_environment()

    assert installs == ["ensure"]
