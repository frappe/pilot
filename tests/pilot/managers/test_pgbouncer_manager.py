from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import PropertyMock, patch

import pytest

from pilot.config import PostgresConfig
from pilot.core.bench.config_files import BenchConfigFiles
from pilot.exceptions import DatabaseError
from pilot.managers.database import PgBouncerManager, PostgresManager
from pilot.managers.processes.systemd import SystemdProcessManager
from tests.pilot.commands.test_commands import make_bench

MODULE = "pilot.managers.database.pgbouncer"


def _manager(tmp_path: Path, **kwargs) -> PgBouncerManager:
    config = PostgresConfig(port=5450, root_password="secret", pgbouncer=True, **kwargs)
    manager = PgBouncerManager(config)
    patch.object(
        PgBouncerManager, "state_dir", new_callable=PropertyMock, return_value=tmp_path / "pgbouncer"
    ).start()
    patch.object(
        PgBouncerManager, "user_unit_dir", new_callable=PropertyMock, return_value=tmp_path / "units"
    ).start()
    return manager


@pytest.fixture(autouse=True)
def _stop_patches():
    yield
    patch.stopall()


def _provision(manager: PgBouncerManager, running: bool = False):
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(manager, "install"),
        patch.object(manager, "is_running", return_value=running),
        patch.object(manager, "restart") as restart,
        patch.object(manager, "enable_and_start") as start,
        patch.object(manager, "_wait_until_reachable"),
        patch(f"{MODULE}.run_command"),
    ):
        manager.provision()
    return restart, start


def test_config_sends_every_database_to_the_server(tmp_path: Path) -> None:
    text = _manager(tmp_path, pgbouncer_port=6451).config_text

    assert "* = host=localhost port=5450\n" in text
    assert "listen_port = 6451\n" in text
    assert "pool_mode = session\n" in text
    assert "auth_user = postgres\n" in text


def test_auth_file_quotes_the_admin_password(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    manager.config.root_password = 'pa"ss'

    assert manager.auth_file_text == '"postgres" "pa""ss"\n'


def test_provision_writes_private_files_and_starts(tmp_path: Path) -> None:
    manager = _manager(tmp_path)

    restart, start = _provision(manager)

    assert manager.config_path.read_text() == manager.config_text
    assert manager.auth_file_path.stat().st_mode & 0o777 == 0o600
    assert "After=pilot-postgres.service\n" in manager.unit_path.read_text()
    restart.assert_not_called()
    start.assert_called_once()


def test_provision_restarts_only_on_a_changed_config(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    _provision(manager)

    restart, _ = _provision(manager, running=True)
    restart.assert_not_called()

    manager.config.pgbouncer_port = 6460
    restart, _ = _provision(manager, running=True)
    restart.assert_called_once()


def test_provision_refuses_macos(tmp_path: Path) -> None:
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=True),
        pytest.raises(DatabaseError, match="Linux"),
    ):
        _manager(tmp_path).provision()


def test_provision_needs_the_admin_password(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    manager.config.root_password = ""
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        pytest.raises(DatabaseError, match="root_password"),
    ):
        manager.provision()


@pytest.mark.parametrize(("enabled", "address"), [(True, ("127.0.0.1", 6450)), (False, ("localhost", 5450))])
def test_sites_use_pgbouncer_only_when_it_is_on(enabled: bool, address: tuple[str, int]) -> None:
    manager = PostgresManager(PostgresConfig(port=5450, pgbouncer=enabled))

    assert manager.site_address == address


def test_web_unit_waits_for_pgbouncer(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    bench.config.db_type = "postgres"
    bench.config.postgres.pgbouncer = True

    assert SystemdProcessManager(bench).database_service == "pilot-pgbouncer.service"


def _site(bench, name: str, host: str, port: int) -> Path:
    path = bench.sites_path / name / "site_config.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"db_name": name, "db_host": host, "db_port": port}))
    return path


def _address(path: Path) -> tuple[str, int]:
    config = json.loads(path.read_text())
    return config["db_host"], config["db_port"]


def test_sites_move_between_the_server_and_pgbouncer(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    bench.config.db_type = "postgres"
    bench.config.postgres.port = 5450
    managed = _site(bench, "a.local", "localhost", 5450)
    other = _site(bench, "b.local", "db.example.com", 5432)

    bench.config.postgres.pgbouncer = True
    BenchConfigFiles(bench).set_postgres_site_addresses()
    assert _address(managed) == ("127.0.0.1", 6450)
    assert _address(other) == ("db.example.com", 5432)

    bench.config.postgres.pgbouncer = False
    BenchConfigFiles(bench).set_postgres_site_addresses()
    assert _address(managed) == ("localhost", 5450)
