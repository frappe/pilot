from __future__ import annotations

import stat
import subprocess
from io import BytesIO
from unittest.mock import MagicMock, Mock, PropertyMock, call, patch

import pytest

from pilot.config import MariaDBConfig
from pilot.core.mariadb_memory import (
    calculate_mariadb_memory,
    calculate_mariadb_variable_limits,
    live_sizing_values,
)
from pilot.exceptions import CommandError, DatabaseError
from pilot.managers.database.dedicated_mariadb import DedicatedMariaDBManager
from pilot.managers.database.mariadb import MariaDBManager
from pilot.managers.database.remote_mariadb import RemoteMariaDBManager
from pilot.managers.database.unassigned_mariadb import UnassignedMariaDBManager
from pilot.managers.platform import HostPlatform

MODULE = "pilot.managers.database.mariadb"
BASE_MODULE = "pilot.managers.database.base"


def _manager(password: str = "root") -> MariaDBManager:
    return MariaDBManager(MariaDBConfig(root_password=password))


def test_socket_path_defaults_under_state_dir() -> None:
    assert _manager().socket_path.endswith("/databases/mariadb/run/mysqld.sock")


def test_socket_path_honors_explicit_value() -> None:
    assert MariaDBManager(MariaDBConfig(socket_path="/tmp/custom.sock")).socket_path == "/tmp/custom.sock"


def test_external_server_does_not_infer_pilot_managed_socket(tmp_path) -> None:
    manager = MariaDBManager(MariaDBConfig(host="db.example.com", existing=True))
    socket = tmp_path / "run" / "mysqld.sock"
    socket.parent.mkdir()
    socket.touch()
    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
    ):
        assert manager.client_socket == ""


def test_default_port_avoids_standard_mysql_port() -> None:
    assert MariaDBConfig().port == 3310


def test_press_unified_memory_sizing_is_adapted_for_pilot() -> None:
    sizing = calculate_mariadb_memory(8192)

    assert sizing.mariadb_memory_mb == 3172
    assert sizing.innodb_buffer_pool_mb == 1660
    assert sizing.max_connections == 50
    assert sizing.key_buffer_mb == 32
    assert sizing.aria_pagecache_mb == 32
    assert sizing.innodb_log_file_mb == 512
    assert sizing.memory_high_mb == 2855
    assert sizing.memory_max_mb == 3172


def test_small_vm_limits_leave_memory_for_other_pilot_processes() -> None:
    sizing = calculate_mariadb_memory(2048)

    assert sizing.innodb_buffer_pool_mb == 128
    assert sizing.max_connections == 50
    assert sizing.innodb_log_file_mb == 48
    assert sizing.memory_high_mb == 384
    assert sizing.memory_max_mb == 512
    assert sizing.memory_max_mb < sizing.total_memory_mb


@pytest.mark.parametrize(
    ("total_memory_mb", "buffer_pool_mb"), [(512, 64), (799, 64), (800, 128), (1024, 128)]
)
def test_a_host_under_800_mb_gets_the_small_buffer_pool(total_memory_mb: int, buffer_pool_mb: int) -> None:
    assert calculate_mariadb_memory(total_memory_mb).innodb_buffer_pool_mb == buffer_pool_mb


def test_a_512_mb_host_gets_a_smaller_mariadb() -> None:
    sizing = calculate_mariadb_memory(512)

    assert sizing.innodb_buffer_pool_mb == 64
    assert sizing.key_buffer_mb == 8
    assert sizing.max_connections == 20
    assert sizing.memory_max_mb == 256
    assert sizing.memory_high_mb == 192


def test_small_vm_variable_limits_use_mariadb_ceiling_not_full_host() -> None:
    limits = calculate_mariadb_variable_limits(2048)

    assert limits.innodb_buffer_pool_min_mb == 128
    assert limits.innodb_buffer_pool_max_mb == 352
    assert limits.innodb_buffer_pool_recommended_mb == 128
    assert limits.max_connections_min == 10
    assert limits.max_connections_max == 50
    assert limits.max_connections_recommended == 50


def test_larger_vm_variable_limits_preserve_press_memory_guards() -> None:
    limits = calculate_mariadb_variable_limits(8192)

    assert limits.innodb_buffer_pool_min_mb == 640
    assert limits.innodb_buffer_pool_max_mb == 2216
    assert limits.innodb_buffer_pool_recommended_mb == 1660
    assert limits.max_connections_min == 10
    assert limits.max_connections_max == 90
    assert limits.max_connections_recommended == 50


@pytest.mark.parametrize("total_memory_mb", [512, 768, 1024, 2048, 3072, 4096, 8192, 16384, 32768])
def test_startup_values_are_inside_configurable_ranges(total_memory_mb: int) -> None:
    sizing = calculate_mariadb_memory(total_memory_mb)
    limits = calculate_mariadb_variable_limits(total_memory_mb)

    assert (
        limits.innodb_buffer_pool_min_mb <= sizing.innodb_buffer_pool_mb <= limits.innodb_buffer_pool_max_mb
    )
    assert limits.max_connections_min <= sizing.max_connections <= limits.max_connections_max


def test_memory_high_does_not_throttle_the_sized_working_set() -> None:
    """An 8 GB host stalls with 2.1 GB RSS under MemoryHigh=1929M, far below MemoryMax."""
    sizing = calculate_mariadb_memory(7740)

    assert sizing.memory_high_mb > 2100
    assert sizing.memory_high_mb >= sizing.memory_max_mb * 0.9


@pytest.mark.parametrize("total_memory_mb", [256, 512, 1024, 2048, 8192])
def test_memory_limits_never_claim_more_than_half_the_host(total_memory_mb: int) -> None:
    sizing = calculate_mariadb_memory(total_memory_mb)

    assert 0 < sizing.memory_high_mb <= sizing.memory_max_mb
    assert sizing.memory_max_mb <= total_memory_mb // 2


@pytest.mark.parametrize(
    ("total_memory_mb", "expected_log_file_mb"),
    [(4096, 128), (8192, 512), (16384, 1024), (32768, 2048)],
)
def test_log_file_size_uses_press_memory_bands(
    total_memory_mb: int,
    expected_log_file_mb: int,
) -> None:
    assert calculate_mariadb_memory(total_memory_mb).innodb_log_file_mb == expected_log_file_mb


def test_existing_defaults_to_false() -> None:
    assert MariaDBConfig().existing is False


def test_existing_is_not_inferred_from_host() -> None:
    assert MariaDBConfig(host="db.example.com").existing is False


def test_install_raises_when_missing_on_linux() -> None:
    m = _manager()
    with (
        patch.object(m, "is_installed", return_value=False),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        pytest.raises(DatabaseError, match=r"install\.sh"),
    ):
        m.install()


def test_start_targets_systemctl_user_on_linux() -> None:
    m = _manager()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch(f"{BASE_MODULE}.run_command") as rc,
    ):
        m.start()
    assert rc.call_args.args[0] == ["systemctl", "--user", "start", "pilot-mariadb.service"]


def test_provision_initialises_and_installs_unit_when_fresh(tmp_path) -> None:
    m = _manager()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(m, "install"),
        patch.object(type(m), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(m, "is_provisioned", return_value=False),
        patch.object(m, "is_running", return_value=False),
        patch.object(m, "_total_memory_mb", return_value=8192),
        patch.object(m, "_install_unit") as install_unit,
        patch.object(m, "install_sizing_unit") as install_sizing_unit,
        patch.object(m, "_reset_failed_state") as reset_failed_state,
        patch.object(m, "_wait_until_reachable"),
        patch.object(m, "secure_installation") as secure,
        patch(f"{MODULE}.run_command") as rc,
        patch(f"{BASE_MODULE}.run_command") as base_rc,
    ):
        m.provision()
        assert m.my_cnf_path.read_text().startswith(
            "# Managed by Pilot.\n# pilot-sized-for-memory-mb = 8192\n[mysqld]\n"
        )
    install_unit.assert_called_once()
    install_sizing_unit.assert_called_once()
    reset_failed_state.assert_called_once()
    secure.assert_called_once()
    argv_calls = [c.args[0] for c in rc.call_args_list]
    assert any("mariadb-install-db" in argv for argv in argv_calls)
    assert base_rc.call_args.args[0] == ["systemctl", "--user", "enable", "--now", "pilot-mariadb.service"]


def test_macos_provision_does_not_write_linux_configuration() -> None:
    manager = _manager()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=True),
        patch.object(manager, "install"),
        patch.object(manager, "_provision_macos") as provision_macos,
        patch.object(manager, "_write_config") as write_config,
    ):
        manager.provision()

    provision_macos.assert_called_once()
    write_config.assert_not_called()


def test_write_config_contains_all_server_settings(tmp_path) -> None:
    manager = MariaDBManager(MariaDBConfig(port=4306))
    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(manager, "_total_memory_mb", return_value=8192),
    ):
        sizing = manager._write_config()

    option_file = tmp_path / "config" / "my.cnf"
    managed_file = tmp_path / "config" / "managed.cnf"
    content = option_file.read_text()
    assert stat.S_IMODE(option_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(managed_file.stat().st_mode) == 0o600
    assert managed_file.read_text() == "# Managed by Pilot's database variable editor.\n[mysqld]\n"
    assert f"!include {managed_file}" in content
    assert f"datadir = {tmp_path / 'data'}" in content
    assert f"socket = {tmp_path / 'run' / 'mysqld.sock'}" in content
    assert f"pid-file = {tmp_path / 'run' / 'mysqld.pid'}" in content
    assert "bind-address = 127.0.0.1" in content
    assert "port = 4306" in content
    assert "character-set-server = utf8mb4" in content
    assert "collation-server = utf8mb4_unicode_ci" in content
    assert "local-infile = OFF" in content
    assert "innodb-stats-persistent-sample-pages = 256" in content
    assert "innodb-snapshot-isolation = OFF" in content
    assert "slave-connections-needed-for-purge = 0" in content
    assert f"innodb-buffer-pool-size = {sizing.innodb_buffer_pool_mb}M" in content
    assert "innodb-buffer-pool-size-max = 2216M" in content
    assert "innodb-buffer-pool-size-auto-min = 640M" in content
    assert f"innodb-log-file-size = {sizing.innodb_log_file_mb}M" in content
    assert f"key-buffer-size = {sizing.key_buffer_mb}M" in content
    assert f"max-connections = {sizing.max_connections}" in content
    assert f"log-error = {manager.error_log_path}" in content
    assert "slow-query-log = ON" in content
    assert f"slow-query-log-file = {manager.slow_log_path}" in content
    assert "long-query-time = 1" in content
    assert "log-output = FILE" in content

    for unsupported_or_unmanaged_option in (
        "innodb-file-format",
        "innodb-file-per-table",
        "innodb-flush-method",
        "innodb-large-prefix",
        "log-bin",
        "query-cache",
    ):
        assert unsupported_or_unmanaged_option not in content


def test_write_config_creates_private_managed_option_file(tmp_path) -> None:
    manager = _manager()
    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(manager, "_total_memory_mb", return_value=8192),
    ):
        manager._write_config()

    managed_file = tmp_path / "config" / "managed.cnf"
    assert stat.S_IMODE(managed_file.stat().st_mode) == 0o600
    assert managed_file.read_text() == "# Managed by Pilot's database variable editor.\n[mysqld]\n"
    assert f"!include {managed_file}" in (tmp_path / "config" / "my.cnf").read_text()


def test_existing_option_file_is_migrated_to_managed_include_once(tmp_path) -> None:
    manager = _manager()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    option_file = config_dir / "my.cnf"
    option_file.write_text("# Managed by Pilot.\n[mysqld]\nport = 3310\n")

    with patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path):
        manager.ensure_managed_config()
        manager.ensure_managed_config()

    include = f"!include {config_dir / 'managed.cnf'}"
    assert option_file.read_text().splitlines().count(include) == 1
    assert stat.S_IMODE(option_file.stat().st_mode) == 0o600
    assert stat.S_IMODE((config_dir / "managed.cnf").stat().st_mode) == 0o600


def test_performance_schema_change_preserves_other_managed_options(tmp_path) -> None:
    manager = _manager()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "my.cnf").write_text("# Managed by Pilot.\n[mysqld]\n")
    (config_dir / "managed.cnf").write_text(
        "# Managed by Pilot's database variable editor.\n[mysqld]\nmax-connections = 50\n"
    )

    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "is_healthy", return_value=True),
        patch.object(manager, "performance_schema_enabled", side_effect=[False, True]),
        patch.object(manager, "_restart_and_wait_healthy") as restart,
    ):
        assert manager.set_performance_schema(True) is True

    managed = (config_dir / "managed.cnf").read_text()
    assert "max-connections = 50" in managed
    assert "performance-schema = ON" in managed
    restart.assert_called_once()


def test_performance_schema_noop_does_not_restart_or_write(tmp_path) -> None:
    manager = _manager()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "my.cnf").write_text("# Managed by Pilot.\n[mysqld]\n")
    managed_file = config_dir / "managed.cnf"
    managed_file.write_text("# Managed by Pilot's database variable editor.\n[mysqld]\n")
    before = managed_file.read_text()

    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "is_healthy", return_value=True),
        patch.object(manager, "performance_schema_enabled", return_value=True),
        patch.object(manager, "_restart_and_wait_healthy") as restart,
    ):
        assert manager.set_performance_schema(True) is False

    assert managed_file.read_text() == before
    restart.assert_not_called()


def test_performance_schema_uses_task_restart_executor(tmp_path) -> None:
    manager = _manager()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "my.cnf").write_text("# Managed by Pilot.\n[mysqld]\n")
    (config_dir / "managed.cnf").write_text("# Managed by Pilot's database variable editor.\n[mysqld]\n")

    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "is_healthy", return_value=True),
        patch.object(manager, "performance_schema_enabled", side_effect=[False, True]),
        patch.object(manager, "_restart_and_wait_healthy") as restart,
    ):
        executor = Mock(side_effect=lambda callback: callback())
        assert manager.set_performance_schema(True, restart_executor=executor) is True

    executor.assert_called_once_with(restart)
    restart.assert_called_once()


def test_failed_performance_schema_change_restores_exact_previous_config(tmp_path) -> None:
    manager = _manager()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "my.cnf").write_text("# Managed by Pilot.\n[mysqld]\n")
    managed_file = config_dir / "managed.cnf"
    previous = "# Managed by Pilot's database variable editor.\n[mysqld]\nmax-connections = 50\n"
    managed_file.write_text(previous)

    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "is_healthy", return_value=True),
        patch.object(manager, "performance_schema_enabled", side_effect=[False, False, False]),
        patch.object(manager, "_restart_and_wait_healthy") as restart,
        pytest.raises(DatabaseError, match="previous configuration was restored"),
    ):
        manager.set_performance_schema(True)

    assert managed_file.read_text() == previous
    assert restart.call_count == 2


def test_performance_schema_reports_when_automatic_rollback_also_fails(tmp_path) -> None:
    manager = _manager()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "my.cnf").write_text("# Managed by Pilot.\n[mysqld]\n")
    (config_dir / "managed.cnf").write_text("# Managed by Pilot's database variable editor.\n[mysqld]\n")

    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "is_healthy", return_value=True),
        patch.object(manager, "performance_schema_enabled", return_value=False),
        patch.object(
            manager,
            "_restart_and_wait_healthy",
            side_effect=[DatabaseError("apply failed"), DatabaseError("rollback failed")],
        ),
        pytest.raises(
            DatabaseError, match="restoring the previous configuration also failed: rollback failed"
        ),
    ):
        manager.set_performance_schema(True)


def test_performance_schema_rejects_non_boolean_before_touching_server() -> None:
    manager = _manager()
    with (
        patch.object(manager, "is_installed") as installed,
        pytest.raises(DatabaseError, match="either enabled or disabled"),
    ):
        manager.set_performance_schema(1)
    installed.assert_not_called()


def test_innodb_buffer_pool_change_applies_live_and_persists_limits(tmp_path) -> None:
    manager = _manager()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "my.cnf").write_text("# Managed by Pilot.\n[mysqld]\n")
    managed_file = config_dir / "managed.cnf"
    managed_file.write_text("# Managed by Pilot's database variable editor.\n[mysqld]\n")
    mib = 1024 * 1024
    state = {
        "innodb_buffer_pool_size": 128 * mib,
        "innodb_buffer_pool_size_max": 352 * mib,
    }

    def set_global(variable: str, value: int) -> None:
        state[variable] = value

    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "is_healthy", return_value=True),
        patch.object(manager, "_total_memory_mb", return_value=2048),
        patch.object(manager, "_unit_memory_mb", return_value=1024),
        patch.object(manager, "_read_global_integer", side_effect=lambda variable: state[variable]),
        patch.object(manager, "_set_global_integer", side_effect=set_global) as update,
        patch.object(manager, "_restart_and_wait_healthy") as restart,
    ):
        assert manager.set_innodb_buffer_pool_size(256) is True

    update.assert_called_once_with("innodb_buffer_pool_size", 256 * mib)
    restart.assert_not_called()
    assert "innodb-buffer-pool-size = 256M" in managed_file.read_text()
    assert "innodb-buffer-pool-size-max = 352M" in managed_file.read_text()
    assert "innodb-buffer-pool-size-auto-min = 128M" in managed_file.read_text()


def test_innodb_buffer_pool_increase_restarts_when_live_ceiling_is_too_low(tmp_path) -> None:
    manager = _manager()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "my.cnf").write_text("# Managed by Pilot.\n[mysqld]\n")
    (config_dir / "managed.cnf").write_text("# Managed by Pilot's database variable editor.\n[mysqld]\n")
    mib = 1024 * 1024
    state = {
        "innodb_buffer_pool_size": 128 * mib,
        "innodb_buffer_pool_size_max": 128 * mib,
    }

    def restart() -> None:
        state["innodb_buffer_pool_size"] = 256 * mib
        state["innodb_buffer_pool_size_max"] = 352 * mib

    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "is_healthy", return_value=True),
        patch.object(manager, "_total_memory_mb", return_value=2048),
        patch.object(manager, "_unit_memory_mb", return_value=1024),
        patch.object(manager, "_read_global_integer", side_effect=lambda variable: state[variable]),
        patch.object(manager, "_set_global_integer") as update,
        patch.object(manager, "_restart_and_wait_healthy", side_effect=restart) as restart_server,
    ):
        assert manager.set_innodb_buffer_pool_size(256) is True

    restart_server.assert_called_once()
    update.assert_not_called()


def test_max_connections_change_applies_live_and_preserves_other_options(tmp_path) -> None:
    manager = _manager()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "my.cnf").write_text("# Managed by Pilot.\n[mysqld]\n")
    managed_file = config_dir / "managed.cnf"
    managed_file.write_text(
        "# Managed by Pilot's database variable editor.\n[mysqld]\nperformance-schema = ON\n"
    )
    state = {"max_connections": 50}

    def set_global(variable: str, value: int) -> None:
        state[variable] = value

    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "is_healthy", return_value=True),
        patch.object(manager, "_total_memory_mb", return_value=2048),
        patch.object(manager, "_unit_memory_mb", return_value=1024),
        patch.object(manager, "_read_global_integer", side_effect=lambda variable: state[variable]),
        patch.object(manager, "_set_global_integer", side_effect=set_global) as update,
    ):
        assert manager.set_max_connections(40) is True

    update.assert_called_once_with("max_connections", 40)
    assert "max-connections = 40" in managed_file.read_text()
    assert "performance-schema = ON" in managed_file.read_text()


def test_failed_dynamic_variable_change_restores_exact_config_and_runtime(tmp_path) -> None:
    manager = _manager()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "my.cnf").write_text("# Managed by Pilot.\n[mysqld]\n")
    managed_file = config_dir / "managed.cnf"
    previous = "# Managed by Pilot's database variable editor.\n[mysqld]\nperformance-schema = OFF\n"
    managed_file.write_text(previous)

    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "is_healthy", return_value=True),
        patch.object(manager, "_total_memory_mb", return_value=2048),
        patch.object(manager, "_unit_memory_mb", return_value=1024),
        patch.object(manager, "_read_global_integer", return_value=50),
        patch.object(manager, "_set_global_integer") as update,
        pytest.raises(DatabaseError, match="previous configuration was restored"),
    ):
        manager.set_max_connections(40)

    assert managed_file.read_text() == previous
    update.assert_called_once_with("max_connections", 40)


@pytest.mark.parametrize(
    ("method", "value", "message"),
    [
        ("set_innodb_buffer_pool_size", True, "whole number"),
        ("set_max_connections", "50", "whole number"),
    ],
)
def test_sizing_actions_reject_non_integer_before_touching_server(
    method: str,
    value,
    message: str,
) -> None:
    manager = _manager()
    with (
        patch.object(manager, "is_installed") as installed,
        pytest.raises(DatabaseError, match=message),
    ):
        getattr(manager, method)(value)
    installed.assert_not_called()


def test_global_integer_helpers_allow_only_known_variables() -> None:
    manager = _manager()
    with (
        patch.object(manager, "connect") as connect,
        pytest.raises(DatabaseError, match="cannot change"),
    ):
        manager._set_global_integer("max_connections; DROP DATABASE mysql", 10)
    connect.assert_not_called()


def test_global_variable_catalog_read_uses_parameterized_names() -> None:
    manager = _manager()
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = [
        ("CONNECT_TIMEOUT", "10"),
        ("INNODB_PRINT_ALL_DEADLOCKS", "ON"),
    ]
    with patch.object(manager, "connect", return_value=connection):
        result = manager.global_variable_values(("connect_timeout", "innodb_print_all_deadlocks"))

    assert result == {
        "connect_timeout": "10",
        "innodb_print_all_deadlocks": "ON",
    }
    sql, parameters = cursor.execute.call_args.args
    assert "IN (%s, %s)" in sql
    assert parameters == ("connect_timeout", "innodb_print_all_deadlocks")
    assert "connect_timeout" not in sql
    connection.close.assert_called_once()


def test_global_variable_catalog_rejects_unknown_name_before_connecting() -> None:
    manager = _manager()
    with (
        patch.object(manager, "connect") as connect,
        pytest.raises(DatabaseError, match="cannot read"),
    ):
        manager.global_variable_values(("connect_timeout; DROP DATABASE mysql",))
    connect.assert_not_called()


def test_safe_configuration_change_applies_live_and_persists(tmp_path) -> None:
    manager = _manager()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "my.cnf").write_text("# Managed by Pilot.\n[mysqld]\n")
    managed_file = config_dir / "managed.cnf"
    managed_file.write_text(
        "# Managed by Pilot's database variable editor.\n[mysqld]\nperformance-schema = OFF\n"
    )
    state = {"connect_timeout": 10}

    def set_value(name, value) -> None:
        state[name] = value

    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "is_healthy", return_value=True),
        patch.object(
            manager,
            "_read_configuration_variable",
            side_effect=lambda name: state[name],
        ),
        patch.object(manager, "_set_configuration_variable", side_effect=set_value) as update,
    ):
        assert manager.set_configuration_variable("connect_timeout", 20) is True

    update.assert_called_once_with("connect_timeout", 20)
    assert "connect-timeout = 20" in managed_file.read_text()
    assert "performance-schema = OFF" in managed_file.read_text()


def test_safe_boolean_configuration_is_written_as_on_or_off(tmp_path) -> None:
    manager = _manager()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "my.cnf").write_text("# Managed by Pilot.\n[mysqld]\n")
    managed_file = config_dir / "managed.cnf"
    managed_file.write_text("# Managed by Pilot's database variable editor.\n[mysqld]\n")
    state = {"innodb_print_all_deadlocks": True}

    def set_value(name, value) -> None:
        state[name] = value

    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "is_healthy", return_value=True),
        patch.object(
            manager,
            "_read_configuration_variable",
            side_effect=lambda name: state[name],
        ),
        patch.object(manager, "_set_configuration_variable", side_effect=set_value),
    ):
        assert manager.set_configuration_variable("innodb_print_all_deadlocks", False) is True

    assert "innodb-print-all-deadlocks = OFF" in managed_file.read_text()


def test_failed_catalog_change_restores_exact_config_and_runtime(tmp_path) -> None:
    manager = _manager()
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "my.cnf").write_text("# Managed by Pilot.\n[mysqld]\n")
    managed_file = config_dir / "managed.cnf"
    previous = "# Managed by Pilot's database variable editor.\n[mysqld]\nperformance-schema = OFF\n"
    managed_file.write_text(previous)

    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "is_healthy", return_value=True),
        patch.object(manager, "_read_configuration_variable", return_value=10),
        patch.object(manager, "_set_configuration_variable") as update,
        patch.object(
            manager,
            "_verify_configuration_variable",
            side_effect=[DatabaseError("verification failed"), None],
        ),
        pytest.raises(DatabaseError, match="previous configuration was restored"),
    ):
        manager.set_configuration_variable("connect_timeout", 20)

    assert managed_file.read_text() == previous
    assert update.call_args_list == [
        call("connect_timeout", 20),
        call("connect_timeout", 10),
    ]


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("connect_timeout", True, "whole number"),
        ("connect_timeout", 1, "at least 2"),
        ("max_connections", 50, "cannot change"),
        ("connect_timeout; DROP DATABASE mysql", 10, "cannot change"),
    ],
)
def test_catalog_change_rejects_invalid_input_before_touching_server(
    name: str,
    value,
    message: str,
) -> None:
    manager = _manager()
    with (
        patch.object(manager, "is_installed") as installed,
        pytest.raises(DatabaseError, match=message),
    ):
        manager.set_configuration_variable(name, value)
    installed.assert_not_called()


def test_database_action_lock_is_released_after_action_failure(tmp_path) -> None:
    manager = _manager()
    with patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path):
        with pytest.raises(RuntimeError, match="action failed"), manager.database_action_lock():
            raise RuntimeError("action failed")

        with manager.database_action_lock():
            pass


def test_database_action_lock_rejects_concurrent_host_action(tmp_path) -> None:
    manager = _manager()
    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        manager.database_action_lock(),
        pytest.raises(DatabaseError, match="Another database action"),
        manager.database_action_lock(),
    ):
        pass


def test_restart_managed_server_verifies_health_under_action_lock(tmp_path) -> None:
    manager = _manager()
    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "_restart_and_wait_healthy") as restart,
    ):
        manager.restart_managed_server()
    restart.assert_called_once()


def test_data_directory_initialization_uses_pilot_option_file(tmp_path) -> None:
    manager = _manager()
    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch(f"{MODULE}.run_command") as run,
    ):
        manager._initialize_data_dir()

    assert run.call_args.args[0] == [
        "mariadb-install-db",
        f"--defaults-file={tmp_path / 'config' / 'my.cnf'}",
        f"--datadir={tmp_path / 'data'}",
        "--skip-test-db",
    ]


def test_linux_unit_starts_with_option_file_and_memory_limits(tmp_path) -> None:
    manager = _manager()
    sizing = calculate_mariadb_memory(8192)
    unit_dir = tmp_path / "units"
    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(type(manager), "user_unit_dir", new_callable=PropertyMock, return_value=unit_dir),
        patch("pilot.managers.platform.HostPlatform.get_executable_path", return_value="/usr/sbin/mariadbd"),
        patch(f"{MODULE}.run_command"),
    ):
        manager._install_unit(sizing)

    content = (unit_dir / "pilot-mariadb.service").read_text()
    assert f"ExecStart=/usr/sbin/mariadbd --defaults-file={tmp_path / 'config' / 'my.cnf'}" in content
    assert "LimitNOFILE=65535" in content
    assert f"MemoryHigh={sizing.memory_high_mb}M" in content
    assert f"MemoryMax={sizing.memory_max_mb}M" in content
    assert "MemorySwapMax=0\n" in content
    assert "Type=notify\nTimeoutStartSec=15min\n" in content and "Type=simple" not in content


def _tune(manager, tmp_path, current_max_mb):
    order = Mock()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "_total_memory_mb", return_value=1024),
        patch.object(manager, "_install_unit") as install_unit,
        patch.object(manager, "_wait_until_healthy"),
        patch.object(manager, "_unit_memory_mb", return_value=current_max_mb),
        patch.object(manager, "_apply_live_sizing", order.live_sizing),
        patch.object(manager, "_set_runtime_memory_limits", order.set_limits),
        patch.object(manager, "_has_released_memory", order.released_memory),
        patch.object(manager, "_restart_and_wait_healthy") as restart,
    ):
        sizing = manager.tune_to_host()
        config = manager.my_cnf_path.read_text()
    restart.assert_not_called()
    install_unit.assert_called_once_with(sizing)
    return sizing, config, [name for name, _args, _kwargs in order.mock_calls]


def test_tune_to_host_applies_the_sizing_live_without_a_restart(tmp_path) -> None:
    sizing, config, _calls = _tune(_manager(), tmp_path, current_max_mb=None)

    expected = calculate_mariadb_memory(1024)
    assert sizing == expected
    assert f"innodb-buffer-pool-size = {expected.innodb_buffer_pool_mb}M" in config


def test_tune_to_host_raises_the_limits_before_the_server_grows(tmp_path) -> None:
    _sizing, _config, calls = _tune(_manager(), tmp_path, current_max_mb=1)

    assert calls == ["set_limits", "live_sizing"]


def test_tune_to_host_lowers_the_limits_after_the_server_shrinks(tmp_path) -> None:
    _sizing, _config, calls = _tune(_manager(), tmp_path, current_max_mb=1_000_000)

    assert calls == ["live_sizing", "released_memory", "set_limits"]


MIB = 1024 * 1024


def test_live_sizing_lowers_the_minimum_before_it_shrinks_the_pool() -> None:
    sizing = calculate_mariadb_memory(2048)
    names = [name for name, _value in live_sizing_values(sizing, 4096 * MIB, 8192 * MIB, set())]

    assert names.index("innodb_buffer_pool_size_auto_min") < names.index("innodb_buffer_pool_size")


def test_live_sizing_grows_the_pool_before_it_raises_the_minimum() -> None:
    sizing = calculate_mariadb_memory(8192)
    names = [name for name, _value in live_sizing_values(sizing, 128 * MIB, 8192 * MIB, set())]

    assert names.index("innodb_buffer_pool_size") < names.index("innodb_buffer_pool_size_auto_min")


def test_live_sizing_keeps_managed_options_and_the_pool_maximum() -> None:
    sizing = calculate_mariadb_memory(8192)
    values = dict(live_sizing_values(sizing, 128 * MIB, 256 * MIB, {"max-connections"}))

    assert "max_connections" not in values
    assert values["innodb_buffer_pool_size"] == 256 * MIB


def test_apply_live_sizing_sets_each_value_and_closes_the_connection(tmp_path) -> None:
    manager = _manager()
    cursor = MagicMock()
    cursor.fetchone.return_value = (128 * MIB, 8192 * MIB)
    connection = MagicMock()
    connection.cursor.return_value.__enter__.return_value = cursor
    sizing = calculate_mariadb_memory(4096)
    with (
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(manager, "connect", return_value=connection),
    ):
        manager.config_dir.mkdir(parents=True)
        manager.managed_cnf_path.write_text("[mysqld]\nmax-connections = 80\n")
        manager._apply_live_sizing(sizing)

    statements = [executed.args for executed in cursor.execute.call_args_list[1:]]
    expected = live_sizing_values(sizing, 128 * MIB, 8192 * MIB, {"max-connections"})
    assert statements == [(f"SET GLOBAL {name} = %s", (value,)) for name, value in expected]
    assert not any("max_connections" in statement for statement, _value in statements)
    connection.close.assert_called_once_with()


def test_runtime_memory_limits_wait_until_the_memory_is_released() -> None:
    manager = _manager()
    sizing = calculate_mariadb_memory(2048)
    usage = [sizing.memory_high_mb + 100, sizing.memory_high_mb - 1]
    with (
        patch.object(manager, "_unit_memory_mb", side_effect=usage),
        patch(f"{MODULE}.time.sleep"),
    ):
        assert manager._has_released_memory(sizing)


def test_runtime_memory_limits_wait_for_the_next_start_while_memory_stays_high() -> None:
    manager = _manager()
    sizing = calculate_mariadb_memory(2048)
    with (
        patch.object(manager, "_unit_memory_mb", return_value=sizing.memory_high_mb + 100),
        patch(f"{MODULE}.time.monotonic", side_effect=[0, 0, 61]),
        patch(f"{MODULE}.time.sleep"),
    ):
        assert not manager._has_released_memory(sizing)


def test_runtime_memory_limits_wait_for_the_next_start_when_memory_is_unknown() -> None:
    manager = _manager()
    sizing = calculate_mariadb_memory(2048)
    with (
        patch.object(manager, "_unit_memory_mb", return_value=None),
        patch(f"{MODULE}.time.monotonic", side_effect=[0, 0, 61]),
        patch(f"{MODULE}.time.sleep"),
    ):
        assert not manager._has_released_memory(sizing)


def test_tune_to_host_keeps_manual_options(tmp_path) -> None:
    manager = _manager()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "_total_memory_mb", return_value=1024),
        patch.object(manager, "_install_unit"),
        patch.object(manager, "_wait_until_healthy"),
        patch.object(manager, "_unit_memory_mb", return_value=None),
        patch.object(manager, "_apply_live_sizing"),
        patch.object(manager, "_has_released_memory"),
        patch.object(manager, "_set_runtime_memory_limits"),
    ):
        manager.config_dir.mkdir(parents=True)
        manager.managed_cnf_path.write_text("[mysqld]\nmax-connections = 80\n")
        manager.tune_to_host()
        managed = manager.managed_cnf_path.read_text()

    assert managed == "[mysqld]\nmax-connections = 80\n"


def test_tune_to_host_refuses_external_server_before_writing(tmp_path) -> None:
    manager = MariaDBManager(MariaDBConfig(existing=True))
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(manager, "_restart_and_wait_healthy") as restart,
        pytest.raises(DatabaseError, match="external MariaDB"),
    ):
        manager.tune_to_host()

    assert not manager.my_cnf_path.exists()
    restart.assert_not_called()


def test_is_provisioned_on_macos_checks_live_server_not_a_marker_file() -> None:
    """macOS provisioning state comes from the live secured server."""
    m = _manager()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=True),
        patch.object(m, "is_running", return_value=False),
    ):
        assert m.is_provisioned() is False  # not running yet
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=True),
        patch.object(m, "is_running", return_value=True),
        patch.object(m, "is_unsecured", return_value=True),
    ):
        assert m.is_provisioned() is False  # up but still passwordless
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=True),
        patch.object(m, "is_running", return_value=True),
        patch.object(m, "is_unsecured", return_value=False),
    ):
        assert m.is_provisioned() is True  # up and already secured


def test_is_provisioned_false_when_data_dir_wiped_but_unit_still_exists(tmp_path) -> None:
    """A stale systemd unit outliving a deleted state dir must not look provisioned."""
    m = _manager()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(type(m), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch(f"{BASE_MODULE}.UserOwnedDBManager.is_provisioned", return_value=True),
    ):
        assert m.is_provisioned() is False


def test_wait_until_reachable_raises_after_timeout() -> None:
    m = _manager()
    with (
        patch.object(m, "is_reachable", return_value=False),
        patch(f"{BASE_MODULE}.time.sleep"),
        pytest.raises(DatabaseError, match="did not become reachable"),
    ):
        m._wait_until_reachable(timeout=0.01)


def test_provision_resets_failed_state_before_restarting_stopped_unit() -> None:
    m = _manager()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(m, "install"),
        patch.object(m, "is_provisioned", return_value=True),
        patch.object(m, "is_running", return_value=False),
        patch.object(m, "_wait_until_reachable"),
        patch.object(m, "secure_installation"),
        patch.object(m, "install_sizing_unit"),
        patch(f"{BASE_MODULE}.run_command") as rc,
        patch(f"{BASE_MODULE}.subprocess.run") as reset_run,
    ):
        m.provision()
    reset_run.assert_called_once()
    assert reset_run.call_args.args[0] == ["systemctl", "--user", "reset-failed", "pilot-mariadb.service"]
    assert rc.call_args.args[0] == ["systemctl", "--user", "enable", "--now", "pilot-mariadb.service"]


def test_provision_reuses_and_enables_already_provisioned_server() -> None:
    """A retry after a pass that stopped once the unit was written still enables it at boot."""
    m = _manager()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(m, "install"),
        patch.object(m, "is_provisioned", return_value=True),
        patch.object(m, "is_running", return_value=True),
        patch.object(m, "_write_config") as write_config,
        patch.object(m, "_install_unit") as install_unit,
        patch.object(m, "_wait_until_reachable"),
        patch.object(m, "secure_installation") as secure,
        patch.object(m, "install_sizing_unit") as install_sizing_unit,
        patch(f"{BASE_MODULE}.run_command") as rc,
    ):
        m.provision()
    install_unit.assert_not_called()
    write_config.assert_not_called()
    install_sizing_unit.assert_called_once()
    assert rc.call_args.args[0] == ["systemctl", "--user", "enable", "--now", "pilot-mariadb.service"]
    secure.assert_called_once()


def test_sql_quote_plain() -> None:
    assert MariaDBManager._sql_quote("hunter2") == "'hunter2'"


def test_sql_quote_escapes_single_quote() -> None:
    assert MariaDBManager._sql_quote("a'b") == "'a\\'b'"


def test_sql_quote_escapes_backslash() -> None:
    assert MariaDBManager._sql_quote("a\\b") == "'a\\\\b'"


def test_secure_installation_noop_when_credentials_valid() -> None:
    manager = _manager()
    with (
        patch.object(manager, "has_valid_credentials", return_value=True),
        patch.object(manager, "_run_sql_as_superuser") as run_sql,
    ):
        manager.secure_installation()
    run_sql.assert_not_called()


def test_secure_installation_creates_and_grants() -> None:
    manager = _manager("s3cret")
    with (
        patch.object(manager, "has_valid_credentials", return_value=False),
        patch.object(manager, "_run_sql_as_superuser") as run_sql,
    ):
        manager.secure_installation()
    run_sql.assert_called_once()
    sql = run_sql.call_args[0][0]
    assert "CREATE USER IF NOT EXISTS 'root'@'localhost' IDENTIFIED BY 's3cret';" in sql
    assert "ALTER USER 'root'@'localhost' IDENTIFIED BY 's3cret';" in sql
    assert "GRANT ALL PRIVILEGES ON *.* TO 'root'@'localhost' WITH GRANT OPTION;" in sql
    assert "DROP USER IF EXISTS ''@'localhost';" in sql
    assert "DROP DATABASE IF EXISTS test;" in sql
    assert "FLUSH PRIVILEGES;" in sql


def test_secure_installation_escapes_malicious_admin_user() -> None:
    """admin_user is SQL-quoted before secure-installation statements."""
    config = MariaDBConfig(root_password="pw", admin_user="root'; DROP TABLE mysql.user; --")
    manager = MariaDBManager(config)
    with (
        patch.object(manager, "has_valid_credentials", return_value=False),
        patch.object(manager, "_run_sql_as_superuser") as run_sql,
    ):
        manager.secure_installation()
    sql = run_sql.call_args[0][0]
    # The attacker's quote must be escaped, not break out of the string literal.
    assert "root\\'; DROP TABLE mysql.user; --" in sql
    assert "CREATE USER IF NOT EXISTS 'root'" not in sql


def test_run_sql_as_superuser_no_sudo() -> None:
    m = _manager()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch(f"{MODULE}.subprocess.run") as run,
    ):
        m._run_sql_as_superuser("SELECT 1;")
    cmd = run.call_args[0][0]
    assert "sudo" not in cmd
    assert cmd[0] == "mariadb"


def test_is_reachable_on_macos_ignores_local_socket_path() -> None:
    """socket_path() (our own _STATE_DIR) is never created on macOS - only
    is_running() is a meaningful signal there."""
    m = _manager()
    with (
        patch.object(m, "is_running", return_value=True),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=True),
    ):
        assert m.is_reachable() is True


def test_run_sql_as_superuser_omits_local_socket_on_macos() -> None:
    """Homebrew's mariadb client owns socket resolution on macOS -
    socket_path() (our own _STATE_DIR) is never created there."""
    m = _manager()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=True),
        patch(f"{MODULE}.subprocess.run") as run,
    ):
        m._run_sql_as_superuser("SELECT 1;")
    cmd = run.call_args[0][0]
    assert cmd == ["mariadb"]


def test_has_valid_credentials_true_on_successful_connect() -> None:
    manager = _manager()
    with patch(f"{MODULE}.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess([], 0)
        assert manager.has_valid_credentials("pw") is True
    # Password is passed via MYSQL_PWD env, never argv.
    args, kwargs = run.call_args
    assert "pw" not in args[0]
    assert kwargs["env"]["MYSQL_PWD"] == "pw"


def test_has_valid_credentials_false_on_error() -> None:
    manager = _manager()
    with patch(f"{MODULE}.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess([], 1)
        assert manager.has_valid_credentials("wrong") is False


def test_has_valid_credentials_times_out() -> None:
    manager = _manager()
    with patch(
        f"{MODULE}.subprocess.run",
        side_effect=subprocess.TimeoutExpired("mariadb", 5),
    ):
        assert manager.has_valid_credentials("wrong") is False


def _client(tmp_path):
    """A signed-in wizard client: the setup routes authenticate like every other route."""
    from admin.backend.app import create_app
    from admin.backend.internal.session import Session
    from pilot.config import BenchConfig
    from pilot.core.bench import Bench

    BenchConfig.write_flat(tmp_path, tmp_path.name, {"admin_enabled": True, "admin_password": "secret"})
    app = create_app(tmp_path)
    app.config["TESTING"] = True
    client = app.test_client()
    client.set_cookie("sid", Session(Bench(tmp_path)).issue_session_token()[0])
    return client


def _post_validate(client, password: str):
    return client.post(
        "/api/v1/setup/database-validations",
        json={"engine": "mariadb", "password": password},
    )


def test_validate_endpoint_will_install_when_not_installed(tmp_path) -> None:
    with patch(f"{MODULE}.MariaDBManager.is_installed", return_value=False):
        resp = _post_validate(_client(tmp_path), "anything")
    assert resp.get_json() == {"engine": "mariadb", "state": "will_install"}


def test_validate_endpoint_will_install_when_not_provisioned(tmp_path) -> None:
    with (
        patch(f"{MODULE}.MariaDBManager.is_installed", return_value=True),
        patch(f"{MODULE}.MariaDBManager.is_provisioned", return_value=False),
    ):
        resp = _post_validate(_client(tmp_path), "anything")
    assert resp.get_json() == {"engine": "mariadb", "state": "will_install"}


def test_validate_endpoint_valid(tmp_path) -> None:
    with (
        patch(f"{MODULE}.MariaDBManager.is_installed", return_value=True),
        patch(f"{MODULE}.MariaDBManager.is_provisioned", return_value=True),
        patch(f"{MODULE}.MariaDBManager.has_valid_credentials", return_value=True),
    ):
        resp = _post_validate(_client(tmp_path), "correct")
    assert resp.get_json() == {"engine": "mariadb", "state": "valid"}


def test_validate_endpoint_invalid(tmp_path) -> None:
    with (
        patch(f"{MODULE}.MariaDBManager.is_installed", return_value=True),
        patch(f"{MODULE}.MariaDBManager.is_provisioned", return_value=True),
        patch(f"{MODULE}.MariaDBManager.has_valid_credentials", return_value=False),
    ):
        resp = _post_validate(_client(tmp_path), "wrong")
    assert resp.get_json() == {"engine": "mariadb", "state": "invalid"}


def test_validate_endpoint_on_macos_checks_password_for_already_secured_server(tmp_path) -> None:
    """macOS validation checks credentials on an already-secured server."""
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=True),
        patch(f"{MODULE}.MariaDBManager.is_installed", return_value=True),
        patch(f"{MODULE}.MariaDBManager.is_running", return_value=True),
        patch(f"{MODULE}.MariaDBManager.is_unsecured", return_value=False),
        patch(f"{MODULE}.MariaDBManager.has_valid_credentials", return_value=False),
    ):
        resp = _post_validate(_client(tmp_path), "wrong")
    assert resp.get_json() == {"engine": "mariadb", "state": "invalid"}


def test_an_existing_unit_stops_mariadb_swapping_live(tmp_path: Path, monkeypatch) -> None:
    from pilot.managers.database import mariadb as module

    manager = _manager()
    unit = tmp_path / "pilot-mariadb.service"
    unit.write_text("[Service]\nMemoryHigh=384M\nMemoryMax=512M\nMemorySwapMax=100M\n")
    commands: list[list[str]] = []
    monkeypatch.setattr(HostPlatform, "is_macos", property(lambda self: False))
    monkeypatch.setattr(type(manager), "unit_path", property(lambda self: unit))
    monkeypatch.setattr(module, "run_command", lambda argv, **kwargs: commands.append(argv))

    manager.keep_out_of_swap()

    assert "MemorySwapMax=0\n" in unit.read_text()
    assert "MemoryMax=512M" in unit.read_text()
    assert commands[0][-1] == "MemorySwapMax=0"
    assert commands[1][-1] == "daemon-reload"


def test_a_failed_live_swap_limit_leaves_the_unit_for_the_retry(tmp_path: Path, monkeypatch) -> None:
    from pilot.managers.database import mariadb as module

    manager = _manager()
    unit = tmp_path / "pilot-mariadb.service"
    unit.write_text("[Service]\nMemorySwapMax=100M\n")
    commands: list[list[str]] = []
    monkeypatch.setattr(HostPlatform, "is_macos", property(lambda self: False))
    monkeypatch.setattr(type(manager), "unit_path", property(lambda self: unit))

    def failing_run(argv, **kwargs):
        raise CommandError("systemctl failed")

    monkeypatch.setattr(module, "run_command", failing_run)
    with pytest.raises(CommandError):
        manager.keep_out_of_swap()
    assert "MemorySwapMax=100M" in unit.read_text()

    monkeypatch.setattr(module, "run_command", lambda argv, **kwargs: commands.append(argv))
    manager.keep_out_of_swap()
    assert commands[0][-1] == "MemorySwapMax=0"
    assert "MemorySwapMax=0\n" in unit.read_text()


def test_keep_out_of_swap_applies_the_live_limit_when_the_unit_is_already_zero(
    tmp_path: Path, monkeypatch
) -> None:
    from pilot.managers.database import mariadb as module

    manager = _manager()
    unit = tmp_path / "pilot-mariadb.service"
    unit.write_text("[Service]\nMemorySwapMax=0\n")
    commands: list[list[str]] = []
    monkeypatch.setattr(HostPlatform, "is_macos", property(lambda self: False))
    monkeypatch.setattr(type(manager), "unit_path", property(lambda self: unit))
    monkeypatch.setattr(module, "run_command", lambda argv, **kwargs: commands.append(argv))

    manager.keep_out_of_swap()

    assert [command[-1] for command in commands] == ["MemorySwapMax=0"]


def test_an_existing_unit_gets_its_memory_high_raised_live(tmp_path: Path, monkeypatch) -> None:
    """MemoryHigh 1 GB under MemoryMax throttles MariaDB below its working set."""
    from pilot.managers.database import mariadb as module

    manager = _manager()
    unit = tmp_path / "pilot-mariadb.service"
    unit.write_text("[Service]\nMemoryHigh=1929M\nMemoryMax=2953M\nMemorySwapMax=100M\n")
    limits = {"MemoryHigh": 1929, "MemoryMax": 2953}
    commands: list[list[str]] = []
    monkeypatch.setattr(HostPlatform, "is_macos", property(lambda self: False))
    monkeypatch.setattr(type(manager), "unit_path", property(lambda self: unit))
    monkeypatch.setattr(manager, "_unit_memory_mb", lambda name: limits[name])
    monkeypatch.setattr(module, "run_command", lambda argv, **kwargs: commands.append(argv))

    assert manager.raise_memory_high() is True
    assert "MemoryHigh=2658M" in unit.read_text()
    assert "MemoryMax=2953M" in unit.read_text()
    assert commands[-1][-1] == "MemoryHigh=2658M"

    limits["MemoryHigh"] = 2658
    assert manager.raise_memory_high() is False


@pytest.mark.parametrize(
    ("sized_for_mb", "host_memory_mb", "sizes"),
    [(4096, 4096, False), (4096, 4150, False), (4096, 4196, True), (8192, 2048, True), (None, 4096, True)],
)
def test_size_for_host_sizes_again_when_the_memory_moved_by_100_mb(
    tmp_path, sized_for_mb: int | None, host_memory_mb: int, sizes: bool
) -> None:
    manager = _manager()
    unit_path = tmp_path / "pilot-mariadb.service"
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(type(manager), "unit_path", new_callable=PropertyMock, return_value=unit_path),
        patch.object(manager, "_total_memory_mb", return_value=host_memory_mb),
        patch.object(manager, "_unit_memory_mb", return_value=None),
        patch.object(manager, "_set_runtime_memory_limits") as set_limits,
    ):
        manager.config_dir.mkdir(parents=True)
        marker = f"# pilot-sized-for-memory-mb = {sized_for_mb}\n" if sized_for_mb else ""
        manager.my_cnf_path.write_text(f"# Managed by Pilot.\n{marker}[mysqld]\n")
        if sized_for_mb:
            unit_path.write_text(manager._render_unit(calculate_mariadb_memory(sized_for_mb)))
        sizing = manager.size_for_host()
        sized_for, my_cnf = manager.sized_for_memory_mb, manager.my_cnf_path.read_text()

    assert (sizing is not None) is sizes
    assert set_limits.called is sizes
    if sizes:
        expected = calculate_mariadb_memory(host_memory_mb)
        assert sized_for == host_memory_mb
        assert f"innodb-buffer-pool-size = {expected.innodb_buffer_pool_mb}M" in my_cnf
        assert f"MemoryMax={expected.memory_max_mb}M" in unit_path.read_text()


def test_size_for_host_applies_unit_limits_that_a_deferred_shrink_left(tmp_path) -> None:
    """tune_to_host writes my.cnf for a smaller share but keeps the old unit until MariaDB shrinks."""
    manager = _manager()
    unit_path = tmp_path / "pilot-mariadb.service"
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(type(manager), "unit_path", new_callable=PropertyMock, return_value=unit_path),
        patch.object(manager, "_total_memory_mb", return_value=4096),
        patch.object(manager, "_unit_memory_mb", return_value=None),
        patch.object(manager, "_set_runtime_memory_limits") as set_limits,
    ):
        manager.config_dir.mkdir(parents=True)
        manager.my_cnf_path.write_text("# Managed by Pilot.\n# pilot-sized-for-memory-mb = 4096\n[mysqld]\n")
        unit_path.write_text(manager._render_unit(calculate_mariadb_memory(4096, memory_share=0.7)))
        sizing = manager.size_for_host()

    assert sizing == calculate_mariadb_memory(4096)
    assert set_limits.called
    assert f"MemoryMax={sizing.memory_max_mb}M" in unit_path.read_text()


def test_a_larger_memory_share_gives_mariadb_more_of_the_host(tmp_path) -> None:
    default = calculate_mariadb_memory(8192)
    larger = calculate_mariadb_memory(8192, memory_share=0.7)

    assert larger.memory_max_mb > default.memory_max_mb
    assert larger.innodb_buffer_pool_mb > default.innodb_buffer_pool_mb
    assert calculate_mariadb_memory(8192, 0.5) == default


def test_tune_to_host_drops_a_buffer_pool_size_saved_on_a_larger_host(tmp_path) -> None:
    manager = _manager()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "_total_memory_mb", return_value=4096),
        patch.object(manager, "_install_unit"),
        patch.object(manager, "_wait_until_healthy"),
        patch.object(manager, "_unit_memory_mb", return_value=None),
        patch.object(manager, "_apply_live_sizing"),
        patch.object(manager, "_has_released_memory"),
        patch.object(manager, "_set_runtime_memory_limits"),
    ):
        manager.config_dir.mkdir(parents=True)
        manager.managed_cnf_path.write_text(
            "[mysqld]\ninnodb-buffer-pool-size = 20480M\ninnodb-buffer-pool-size-max = 21000M\nmax-connections = 80\n"
        )
        manager.tune_to_host()
        managed = manager.managed_cnf_path.read_text()

    assert "innodb-buffer-pool-size" not in managed
    assert "max-connections = 80" in managed


def test_tune_to_host_keeps_the_old_unit_while_the_shrink_waits(tmp_path) -> None:
    manager = _manager()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(manager, "is_installed", return_value=True),
        patch.object(manager, "is_provisioned", return_value=True),
        patch.object(manager, "_total_memory_mb", return_value=1024),
        patch.object(manager, "_install_unit") as install_unit,
        patch.object(manager, "_wait_until_healthy"),
        patch.object(manager, "_unit_memory_mb", return_value=1_000_000),
        patch.object(manager, "_apply_live_sizing"),
        patch.object(manager, "_has_released_memory", return_value=False),
    ):
        manager.tune_to_host()

    install_unit.assert_not_called()


def test_the_sizing_unit_runs_before_every_mariadb_start(tmp_path) -> None:
    manager = _manager()
    with (
        patch.object(type(manager), "user_unit_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch(f"{MODULE}.run_command") as run,
    ):
        manager.install_sizing_unit()

    unit = (tmp_path / "pilot-mariadb-sizing.service").read_text()
    assert "Before=pilot-mariadb.service" in unit
    assert "WantedBy=pilot-mariadb.service" in unit
    assert unit.split("ExecStart=")[1].split("\n")[0].endswith(" -m pilot.internal.mariadb_startup")
    assert "RemainAfterExit=yes" in unit
    assert any("enable" in call.args[0] for call in run.call_args_list)


def test_client_command_uses_homebrew_default_socket_on_macos() -> None:
    manager = _manager()

    with patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=True):
        command = manager._client_command()

    assert command == ["mariadb", "--connect-timeout=5", "-u", "root", "--batch"]


@pytest.mark.parametrize("maximum", [256, 512, 4096, None])
def test_buffer_pool_limits_respect_effective_memory_max(maximum: int | None) -> None:
    manager = _manager()
    host_limits = calculate_mariadb_variable_limits(8192)
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(manager, "_total_memory_mb", return_value=8192),
        patch.object(manager, "_unit_memory_mb", return_value=maximum),
    ):
        limits = manager.variable_limits()
    expected = host_limits.innodb_buffer_pool_max_mb
    if maximum is not None:
        expected = min(expected, maximum - 1)
    assert limits.innodb_buffer_pool_max_mb == expected
    assert limits.innodb_buffer_pool_recommended_mb <= expected
    assert limits.max_connections_max == host_limits.max_connections_max


@pytest.mark.parametrize("size_mb", [1024, 1025])
def test_buffer_pool_setter_rechecks_memory_max_before_writing(tmp_path, size_mb: int) -> None:
    manager = _manager()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(type(manager), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(manager, "_require_linux_managed_server"),
        patch.object(manager, "_require_healthy_server"),
        patch.object(manager, "_total_memory_mb", return_value=8192),
        patch.object(manager, "_unit_memory_mb", side_effect=[2048, 1024]),
        patch.object(manager, "ensure_managed_config") as write_config,
    ):
        assert manager.variable_limits().innodb_buffer_pool_max_mb >= size_mb
        with pytest.raises(DatabaseError, match="cannot be greater than 1023"):
            manager.set_innodb_buffer_pool_size(size_mb)
    write_config.assert_not_called()


@pytest.mark.parametrize("macos", [True, False])
def test_external_client_command_keeps_the_selected_host_and_port(macos: bool) -> None:
    manager = MariaDBManager(MariaDBConfig(existing=True, host="db.example.test", port=3307))
    with patch(
        "pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=macos
    ):
        command = manager._client_command()
    assert command[-4:] == ["-h", "db.example.test", "-P", "3307"]


def test_external_client_command_honors_an_explicit_socket_on_macos() -> None:
    manager = MariaDBManager(MariaDBConfig(existing=True, socket_path="/tmp/external-mariadb.sock"))
    with patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=True):
        command = manager._client_command()
    assert "--socket=/tmp/external-mariadb.sock" in command
    assert "-h" not in command


def test_admin_sql_connects_within_the_client_timeout_but_lets_the_batch_run_longer() -> None:
    manager = _manager()
    with patch("subprocess.run") as run:
        manager.run_admin_sql("CREATE DATABASE `site`;")

    argv = run.call_args.args[0]
    assert f"--connect-timeout={manager.client_timeout}" in argv
    # A clone's CREATE DATABASE and GRANT batch took over 5 s on a loaded host (#847).
    assert run.call_args.kwargs["timeout"] == manager.admin_sql_timeout > manager.client_timeout


def test_provision_checks_for_a_server_while_holding_the_provision_lock(tmp_path) -> None:
    manager = _manager()
    events = []
    lock = MagicMock()
    lock.return_value.__enter__.side_effect = lambda: events.append("locked")
    lock.return_value.__exit__.side_effect = lambda *args: events.append("unlocked")

    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(manager, "install"),
        patch.object(type(manager), "config_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(manager, "is_provisioned", side_effect=lambda: events.append("checked") or True),
        patch.object(manager, "_initialize_data_dir") as initialize,
        patch.object(manager, "install_sizing_unit"),
        patch.object(manager, "enable_and_start"),
        patch.object(manager, "_wait_until_reachable"),
        patch.object(manager, "secure_installation"),
        patch(f"{MODULE}.exclusive_file_lock", lock),
    ):
        manager.provision()

    # A bench initialised in parallel waits, then finds the server the first one created.
    lock.assert_called_once_with(tmp_path / "provision")
    assert events == ["locked", "checked", "unlocked"]
    initialize.assert_not_called()


@pytest.mark.parametrize(
    ("existing", "is_macos", "host"),
    [(False, False, "127.0.0.1"), (True, False, "db.example.com"), (False, True, "db.example.com")],
)
def test_sites_reach_pilots_server_on_the_loopback_address(existing: bool, is_macos: bool, host: str) -> None:
    manager = MariaDBManager(MariaDBConfig(host="db.example.com", existing=existing))
    with patch.object(HostPlatform, "is_macos", new_callable=PropertyMock, return_value=is_macos):
        assert manager.site_host == host


# The boot sizing unit builds its manager this way too, so a dedicated server keeps its whole-VM sizing.
@pytest.mark.parametrize(
    ("config", "manager_class", "is_on_another_host"),
    [
        pytest.param(MariaDBConfig(), MariaDBManager, False, id="local"),
        pytest.param(
            MariaDBConfig(host="db.example.com", existing=True), MariaDBManager, True, id="existing"
        ),
        pytest.param(MariaDBConfig(dedicated=True), DedicatedMariaDBManager, False, id="dedicated"),
        pytest.param(
            MariaDBConfig(host="fdaa:1:2::3", remote=True, agent_token="token"),
            RemoteMariaDBManager,
            True,
            id="remote",
        ),
        pytest.param(MariaDBConfig(unassigned=True), UnassignedMariaDBManager, True, id="unassigned"),
    ],
)
def test_each_config_gets_the_manager_for_where_its_server_runs(
    config: MariaDBConfig, manager_class: type, is_on_another_host: bool
) -> None:
    manager = MariaDBManager.for_config(config)

    assert type(manager) is manager_class
    assert manager.is_on_another_host is is_on_another_host


def test_an_unassigned_host_reads_as_unreachable_without_running_a_client() -> None:
    manager = MariaDBManager.for_config(MariaDBConfig(unassigned=True))

    with patch("subprocess.run") as run:
        assert not (manager.is_running() or manager.is_reachable() or manager.is_healthy())
        assert not manager.has_valid_credentials()

    run.assert_not_called()


@pytest.mark.parametrize(
    "operation",
    [
        pytest.param(lambda manager: manager.provision(), id="provision"),
        pytest.param(lambda manager: manager.connect(), id="connect"),
        pytest.param(lambda manager: manager.run_admin_sql("SELECT 1;"), id="sql"),
        pytest.param(lambda manager: manager.import_sql("_site", BytesIO(b"")), id="import"),
        pytest.param(lambda manager: manager.restart(), id="restart"),
        pytest.param(lambda manager: manager.tune_to_host(), id="sizing"),
    ],
)
def test_an_unassigned_host_refuses_what_needs_a_server(operation) -> None:
    manager = MariaDBManager.for_config(MariaDBConfig(unassigned=True))

    with (
        patch.object(HostPlatform, "is_macos", new_callable=PropertyMock, return_value=False),
        patch("subprocess.run") as run,
        pytest.raises(DatabaseError, match='no database server yet. Attach one with "pilot setup remote-database'),
    ):
        operation(manager)

    run.assert_not_called()


def test_a_local_server_takes_its_admin_and_accounts_on_this_host() -> None:
    manager = MariaDBManager.for_config(MariaDBConfig())
    assert manager.get_admin_host() == "localhost"
    assert manager.get_account_host() == "%"


def test_removing_the_local_server_stops_it_and_deletes_its_units_and_data(tmp_path) -> None:
    units = tmp_path / "units"
    (units / "pilot-mariadb.service.d").mkdir(parents=True)
    for name in ("pilot-mariadb.service", "pilot-mariadb-sizing.service"):
        (units / name).write_text("[Unit]\n")
    state = tmp_path / "databases" / "mariadb"
    (state / "data").mkdir(parents=True)
    manager = _manager()

    with (
        patch.object(MariaDBManager, "user_unit_dir", new_callable=PropertyMock, return_value=units),
        patch.object(MariaDBManager, "state_dir", new_callable=PropertyMock, return_value=state),
        patch(f"{MODULE}.HostPlatform") as platform,
        patch("pilot.managers.database.base.HostPlatform", platform),
        patch(f"{MODULE}.subprocess.run") as run,
        patch(f"{MODULE}.run_command") as run_command,
    ):
        platform.return_value.is_macos = False
        run.return_value.returncode = 3
        manager.remove_local_server()

    # One call for each unit, so a missing sizing unit does not keep the server running.
    assert [call.args[0][-3:] for call in run.call_args_list] == [
        ["disable", "--now", "pilot-mariadb.service"],
        ["disable", "--now", "pilot-mariadb-sizing.service"],
        ["--user", "is-active", "pilot-mariadb.service"],
    ]
    assert run_command.call_args.args[0][-1] == "daemon-reload"
    assert list(units.iterdir()) == []
    assert not state.exists()


def test_a_local_server_that_does_not_stop_keeps_its_units_and_data(tmp_path) -> None:
    """Deleting the unit and the data directory of a running server would orphan it."""
    units = tmp_path / "units"
    units.mkdir()
    (units / "pilot-mariadb.service").write_text("[Unit]\n")
    state = tmp_path / "databases" / "mariadb"
    (state / "data").mkdir(parents=True)
    manager = _manager()

    with (
        patch.object(MariaDBManager, "user_unit_dir", new_callable=PropertyMock, return_value=units),
        patch.object(MariaDBManager, "state_dir", new_callable=PropertyMock, return_value=state),
        patch(f"{MODULE}.HostPlatform") as platform,
        patch("pilot.managers.database.base.HostPlatform", platform),
        patch(f"{MODULE}.subprocess.run") as run,
        patch(f"{MODULE}.run_command") as run_command,
        pytest.raises(DatabaseError, match="did not stop"),
    ):
        platform.return_value.is_macos = False
        # `systemctl is-active` exits 0 for a running unit.
        run.return_value.returncode = 0
        manager.remove_local_server()

    run_command.assert_not_called()
    assert (units / "pilot-mariadb.service").exists()
    assert (state / "data").is_dir()


def test_macos_has_no_local_server_of_pilots_to_remove(tmp_path) -> None:
    """Homebrew owns the server there, so a host that moved to a remote server leaves it alone."""
    manager = _manager()

    with (
        patch(f"{MODULE}.HostPlatform") as platform,
        patch(f"{MODULE}.subprocess.run") as run,
        patch(f"{MODULE}.run_command") as run_command,
    ):
        platform.return_value.is_macos = True
        manager.remove_local_server()

    run.assert_not_called()
    run_command.assert_not_called()
