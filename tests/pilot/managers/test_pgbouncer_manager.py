from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import PropertyMock, patch

import pytest

from pilot.config import PostgresConfig
from pilot.core.bench.config_files import BenchConfigFiles
from pilot.core.bench.production import BenchProduction
from pilot.exceptions import BenchError, DatabaseError
from pilot.managers.database import PgBouncerManager, PostgresManager
from pilot.managers.processes.systemd import SystemdProcessManager
from tests.pilot.commands.test_commands import make_bench

MODULE = "pilot.managers.database.pgbouncer"


@pytest.fixture(autouse=True)
def pgbouncer_dirs(tmp_path: Path):
    with (
        patch.object(
            PgBouncerManager, "state_dir", new_callable=PropertyMock, return_value=tmp_path / "pgbouncer"
        ),
        patch.object(
            PgBouncerManager, "user_unit_dir", new_callable=PropertyMock, return_value=tmp_path / "units"
        ),
        patch.object(PgBouncerManager, "version", new_callable=PropertyMock, return_value=(1, 22, 0)),
    ):
        yield


def _manager(**kwargs) -> PgBouncerManager:
    return PgBouncerManager(PostgresConfig(port=5450, root_password="secret", pgbouncer=True, **kwargs))


@contextmanager
def _host(running: bool = False, port_in_use: bool = False, login: bool = True):
    """A Linux host where PgBouncer installs and starts without running it."""
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(PgBouncerManager, "install"),
        patch.object(PgBouncerManager, "is_reachable", return_value=port_in_use),
        patch.object(PgBouncerManager, "is_port_in_use", return_value=port_in_use),
        patch.object(PgBouncerManager, "is_running", return_value=running),
        patch.object(PgBouncerManager, "restart") as restart,
        patch.object(PgBouncerManager, "_control") as control,
        patch.object(PostgresManager, "max_connections", new_callable=PropertyMock, return_value=100),
        patch.object(PgBouncerManager, "enable_and_start") as start,
        patch.object(PgBouncerManager, "_wait_until_reachable"),
        patch.object(PgBouncerManager, "is_login_accepted", return_value=login),
        patch(f"{MODULE}.run_command"),
        patch("pilot.core.server.Server.bench_paths", new_callable=PropertyMock, return_value=[]),
    ):
        yield restart, start, control


def _provision(
    manager: PgBouncerManager, running: bool = False, port_in_use: bool = False, pool_size: int = 20
):
    with _host(running, port_in_use) as (restart, start, control):
        manager.provision(pool_size)
    return restart, start, control


def test_config_sends_every_database_to_the_server_over_ipv4() -> None:
    text = _manager(pgbouncer_port=6451).get_config_text(20)

    assert "* = host=127.0.0.1 port=5450\n" in text
    assert "postgres = host=127.0.0.1 port=5450 pool_size=2\n" in text
    assert "listen_port = 6451\n" in text
    assert "pool_mode = session\n" in text
    assert "auth_user = postgres\n" in text
    assert "FROM pg_catalog.pg_authid WHERE rolname = $1 AND rolcanlogin" in text
    assert "WHEN rolvaliduntil < now() THEN NULL" in text


def test_config_shares_one_auth_pool_and_retries_logins_quickly() -> None:
    text = _manager().get_config_text(20)

    assert "auth_dbname = postgres\n" in text
    assert "server_login_retry = 1\n" in text


def test_provision_refuses_pgbouncer_before_1_19() -> None:
    manager = _manager()

    with (
        patch.object(PgBouncerManager, "version", new_callable=PropertyMock, return_value=(1, 18, 0)),
        pytest.raises(DatabaseError, match=r"1\.18\.0 is too old"),
    ):
        _provision(manager)

    assert not manager.config_path.exists()


def test_config_keeps_a_remote_host() -> None:
    assert "* = host=db.example.com port=5450\n" in _manager(host="db.example.com").get_config_text(20)


def test_auth_file_quotes_the_admin_password() -> None:
    manager = _manager()
    manager.config.root_password = 'pa"ss'

    assert manager.auth_file_text == '"postgres" "pa""ss"\n'


def test_unit_requires_only_pilots_own_postgres() -> None:
    assert "Requires=pilot-postgres.service\n" in _manager().unit_text
    assert "pilot-postgres" not in _manager(existing=True).unit_text


def test_provision_writes_private_files_and_starts() -> None:
    manager = _manager()

    restart, start, _ = _provision(manager)

    assert manager.config_path.read_text() == manager.get_config_text(20)
    assert manager.auth_file_path.stat().st_mode & 0o777 == 0o600
    assert manager.listen_port == 6450
    restart.assert_not_called()
    start.assert_called_once()


def test_provision_restarts_only_on_a_changed_config() -> None:
    manager = _manager()
    _provision(manager)

    restart, _, _ = _provision(manager, running=True)
    restart.assert_not_called()

    manager.config.pgbouncer_port = 6460
    restart, _, _ = _provision(manager, running=True)
    restart.assert_called_once()


def test_a_new_pool_size_reloads_without_a_restart() -> None:
    manager = _manager()
    _provision(manager)

    restart, _, control = _provision(manager, running=True, pool_size=8)

    restart.assert_not_called()
    control.assert_called_once_with("reload")
    assert "default_pool_size = 8\n" in manager.config_path.read_text()


@pytest.mark.parametrize(("sites", "pool_size"), [(0, 80), (1, 80), (10, 8), (40, 2), (100, 2)])
def test_sites_share_the_connections_postgres_allows(sites: int, pool_size: int) -> None:
    with patch.object(PostgresManager, "max_connections", new_callable=PropertyMock, return_value=100):
        assert _manager().get_pool_size(sites) == pool_size


def test_provision_refuses_a_port_another_service_holds() -> None:
    with pytest.raises(DatabaseError, match="in use"):
        _provision(_manager(), port_in_use=True)


def test_provision_refuses_macos() -> None:
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=True),
        pytest.raises(DatabaseError, match="Linux"),
    ):
        _manager().provision(20)


def test_provision_needs_the_admin_password() -> None:
    manager = _manager()
    manager.config.root_password = ""
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        pytest.raises(DatabaseError, match="root_password"),
    ):
        manager.provision(20)


def test_sites_use_pgbouncer_only_once_it_is_set_up() -> None:
    manager = PostgresManager(PostgresConfig(port=5450, pgbouncer=True))
    assert manager.site_address == ("localhost", 5450)

    _provision(_manager())
    assert manager.site_address == ("127.0.0.1", 6450)

    manager.config.pgbouncer = False
    assert manager.site_address == ("localhost", 5450)


def test_web_unit_waits_for_pgbouncer_once_it_is_set_up(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    bench.config.db_type = "postgres"
    bench.config.postgres.pgbouncer = True
    assert SystemdProcessManager(bench).database_service == "pilot-postgres.service"

    _provision(_manager())
    assert SystemdProcessManager(bench).database_service == "pilot-pgbouncer.service"


def _site(bench, name: str, host: str, port: int) -> Path:
    path = bench.sites_path / name / "site_config.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"db_name": name, "db_password": "pw", "db_host": host, "db_port": port}))
    return path


def _address(path: Path) -> tuple[str, int]:
    config = json.loads(path.read_text())
    return config["db_host"], config["db_port"]


def _postgres_bench(tmp_path: Path):
    bench = make_bench(tmp_path)
    bench.config.db_type = "postgres"
    bench.config.postgres.port = 5450
    bench.config.postgres.root_password = "secret"
    return bench


def test_sites_move_between_the_server_and_pgbouncer(tmp_path: Path) -> None:
    bench = _postgres_bench(tmp_path)
    managed = _site(bench, "a.local", "localhost", 5450)
    other = _site(bench, "b.local", "db.example.com", 5432)
    _provision(_manager())

    ports = PgBouncerManager(bench.config.postgres).ports

    bench.config.postgres.pgbouncer = True
    with _host():
        BenchConfigFiles(bench).set_postgres_site_addresses(ports)
    assert _address(managed) == ("127.0.0.1", 6450)
    assert _address(other) == ("db.example.com", 5432)

    bench.config.postgres.pgbouncer = False
    BenchConfigFiles(bench).set_postgres_site_addresses(ports)
    assert _address(managed) == ("localhost", 5450)


def test_setup_moves_sites_off_the_previous_pgbouncer_port(tmp_path: Path) -> None:
    bench = _postgres_bench(tmp_path)
    bench.config.postgres.pgbouncer = True
    _provision(_manager())
    site = _site(bench, "a.local", "127.0.0.1", 6450)

    bench.config.postgres.pgbouncer_port = 6460
    with _host():
        BenchProduction(bench).setup_pgbouncer()

    assert _address(site) == ("127.0.0.1", 6460)


def test_a_refused_site_stays_on_the_server(tmp_path: Path) -> None:
    bench = _postgres_bench(tmp_path)
    bench.config.postgres.pgbouncer = True
    site = _site(bench, "a.local", "localhost", 5450)

    with _host(login=False):
        assert BenchProduction(bench).setup_pgbouncer() == ["a.local"]

    assert _address(site) == ("localhost", 5450)


def test_a_refused_login_does_not_strand_sites_on_the_previous_port(tmp_path: Path) -> None:
    bench = _postgres_bench(tmp_path)
    bench.config.postgres.pgbouncer = True
    _provision(_manager())
    joining = _site(bench, "a.local", "localhost", 5450)
    following = _site(bench, "b.local", "127.0.0.1", 6450)

    bench.config.postgres.pgbouncer_port = 6460
    with _host(login=False):
        assert BenchProduction(bench).setup_pgbouncer() == ["a.local"]

    assert _address(joining) == ("localhost", 5450)
    assert _address(following) == ("127.0.0.1", 6460)


def test_pools_shrink_when_a_site_is_added(tmp_path: Path) -> None:
    bench = _postgres_bench(tmp_path)
    bench.config.postgres.pgbouncer = True
    _site(bench, "a.local", "127.0.0.1", 6450)
    _provision(_manager(), pool_size=80)
    _site(bench, "b.local", "127.0.0.1", 6450)

    with _host(running=True):
        bench.resize_pgbouncer_pools()

    assert "default_pool_size = 40\n" in PgBouncerManager(bench.config.postgres).config_path.read_text()


def test_a_failed_resize_reports_and_keeps_the_site_task_going(tmp_path: Path) -> None:
    bench = _postgres_bench(tmp_path)
    bench.config.postgres.pgbouncer = True
    _provision(_manager())
    messages: list[str] = []

    with patch.object(
        PostgresManager,
        "max_connections",
        new_callable=PropertyMock,
        side_effect=DatabaseError("psql timed out"),
    ):
        bench.resize_pgbouncer_pools(messages.append)

    assert "Could not resize the PgBouncer pools (psql timed out)" in messages[0]


def test_turning_pgbouncer_off_frees_the_web_units_before_removing_it(tmp_path: Path) -> None:
    bench = _postgres_bench(tmp_path)
    bench.config.production.enabled = True
    bench.config.production.process_manager = "systemd"
    manager = _manager()
    _provision(manager)
    site = _site(bench, "a.local", "127.0.0.1", 6450)
    steps: list[str] = []

    bench.config.postgres.pgbouncer = False
    with (
        patch.object(SystemdProcessManager, "is_configured", return_value=True),
        patch.object(
            SystemdProcessManager,
            "write_config",
            autospec=True,
            side_effect=lambda systemd: steps.append(systemd.database_service),
        ),
        patch.object(
            SystemdProcessManager, "reload_manager_config", side_effect=lambda: steps.append("reload")
        ),
        patch(f"{MODULE}.run_command", side_effect=lambda argv, **kwargs: steps.append(" ".join(argv[-3:]))),
        patch("pilot.core.server.Server.bench_paths", new_callable=PropertyMock, return_value=[]),
    ):
        BenchProduction(bench).setup_pgbouncer()

    assert _address(site) == ("localhost", 5450)
    assert steps[:3] == ["pilot-postgres.service", "reload", "disable --now pilot-pgbouncer.service"]
    assert not manager.is_provisioned()


def test_a_new_port_waits_for_setup_production(tmp_path: Path) -> None:
    bench = _postgres_bench(tmp_path)
    bench.config.postgres.pgbouncer = True
    _provision(_manager())
    _site(bench, "a.local", "127.0.0.1", 6450)
    messages: list[str] = []

    bench.config.postgres.pgbouncer_port = 6460
    with _host(running=True), patch.object(PgBouncerManager, "write_and_start") as write_and_start:
        bench.resize_pgbouncer_pools(messages.append)
        address = PostgresManager(bench.config.postgres).site_address

    write_and_start.assert_not_called()
    assert "new port" in messages[0]
    assert address == ("127.0.0.1", 6450)


@pytest.mark.parametrize(("version", "signal"), [((1, 22, 1), "SIGTERM"), ((1, 23, 0), "SIGQUIT")])
def test_stop_does_not_wait_for_clients(version: tuple[int, ...], signal: str) -> None:
    with patch.object(PgBouncerManager, "version", new_callable=PropertyMock, return_value=version):
        unit = _manager().unit_text

    assert f"KillSignal={signal}\n" in unit
    assert "TimeoutStopSec=15\n" in unit


def test_a_failed_first_setup_removes_the_unit() -> None:
    manager = _manager()

    with (
        _host(),
        patch.object(PgBouncerManager, "_wait_until_reachable", side_effect=DatabaseError("not reachable")),
        pytest.raises(DatabaseError),
    ):
        manager.provision(20)

    assert not manager.is_provisioned()


def test_a_failed_later_setup_keeps_the_unit() -> None:
    manager = _manager()
    _provision(manager)

    with (
        _host(running=True),
        patch.object(PgBouncerManager, "_wait_until_reachable", side_effect=DatabaseError("not reachable")),
        pytest.raises(DatabaseError),
    ):
        manager.provision(30)

    assert manager.is_provisioned()


def test_setup_leaves_sites_alone_when_pgbouncer_was_never_on(tmp_path: Path) -> None:
    bench = _postgres_bench(tmp_path)
    site = _site(bench, "a.local", "127.0.0.1", 6450)
    broken = bench.sites_path / "b.local" / "site_config.json"
    broken.parent.mkdir()
    broken.write_text("{")

    BenchProduction(bench).setup_pgbouncer()

    assert _address(site) == ("127.0.0.1", 6450)


def test_readiness_probes_the_port_pgbouncer_listens_on() -> None:
    manager = _manager()
    _provision(manager)
    manager.config.pgbouncer_port = 6460

    with patch.object(PgBouncerManager, "is_port_in_use", return_value=True) as is_port_in_use:
        assert manager.is_reachable()

    is_port_in_use.assert_called_once_with(6450)


def test_an_interrupted_port_move_finishes_on_the_next_setup(tmp_path: Path) -> None:
    bench = _postgres_bench(tmp_path)
    bench.config.postgres.pgbouncer = True
    _provision(_manager())
    site = _site(bench, "a.local", "127.0.0.1", 6450)

    bench.config.postgres.pgbouncer_port = 6460
    with (
        _host(),
        patch.object(BenchConfigFiles, "set_postgres_site_addresses", side_effect=BenchError("interrupted")),
        pytest.raises(BenchError),
    ):
        BenchProduction(bench).setup_pgbouncer()
    with _host(running=True):
        BenchProduction(bench).setup_pgbouncer()

    assert _address(site) == ("127.0.0.1", 6460)
    assert not PgBouncerManager(bench.config.postgres).previous_ports_path.exists()


def test_setup_reloads_even_when_the_config_is_unchanged() -> None:
    manager = _manager()
    _provision(manager)

    _, _, control = _provision(manager, running=True)

    control.assert_called_once_with("reload")


def test_setup_checks_pgbouncer_before_it_stops_anything(tmp_path: Path) -> None:
    bench = _postgres_bench(tmp_path)
    bench.config.postgres.pgbouncer = True

    with (
        _host(),
        patch.object(PgBouncerManager, "version", new_callable=PropertyMock, return_value=(1, 18, 0)),
        pytest.raises(DatabaseError, match="too old"),
    ):
        bench.check_pgbouncer()
