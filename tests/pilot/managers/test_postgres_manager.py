from __future__ import annotations

import subprocess
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

from pilot.config import PostgresConfig
from pilot.exceptions import DatabaseError
from pilot.internal.postgres_startup import run as run_sizing
from pilot.managers.database.postgres import PostgresManager

MODULE = "pilot.managers.database.postgres"
BASE_MODULE = "pilot.managers.database.base"


def _mgr(**kwargs) -> PostgresManager:
    return PostgresManager(PostgresConfig(**kwargs))


def test_existing_defaults_to_false() -> None:
    assert PostgresConfig().existing is False


def test_existing_is_not_inferred_from_host() -> None:
    assert PostgresConfig(host="db.example.com").existing is False


def test_is_installed_checks_binaries() -> None:
    with patch(
        "pilot.managers.platform.HostPlatform.get_executable_path",
        side_effect=lambda n: "/usr/bin/psql" if n == "psql" else None,
    ):
        assert _mgr().is_installed() is True
    with patch("pilot.managers.platform.HostPlatform.get_executable_path", return_value=None):
        assert _mgr().is_installed() is False


def test_install_skips_when_present() -> None:
    m = _mgr()
    with (
        patch.object(m, "is_installed", return_value=True),
        patch(f"{BASE_MODULE}.get_package_manager") as gpm,
    ):
        m.install()
    gpm.assert_not_called()


def test_install_raises_when_missing_on_linux() -> None:
    m = _mgr()
    with (
        patch.object(m, "is_installed", return_value=False),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        pytest.raises(DatabaseError, match=r"install\.sh"),
    ):
        m.install()


def test_install_uses_brew_formula_on_macos() -> None:
    m, pkg = _mgr(), MagicMock()
    with (
        patch.object(m, "is_installed", return_value=False),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=True),
        patch.object(m, "_installed_brew_formula", return_value=None),
        patch(f"{BASE_MODULE}.get_package_manager", return_value=pkg),
    ):
        m.install()
    pkg.install.assert_called_once_with("postgresql@16")


def test_secure_skips_when_no_password() -> None:
    m = _mgr(root_password="")
    with (
        patch.object(m, "has_valid_credentials") as cc,
        patch.object(m, "_run_sql_as_superuser") as run,
    ):
        m.secure()
    cc.assert_not_called()
    run.assert_not_called()


def test_secure_noop_when_credentials_already_work() -> None:
    m = _mgr(root_password="pw")
    with (
        patch.object(m, "has_valid_credentials", return_value=True),
        patch.object(m, "_run_sql_as_superuser") as run,
    ):
        m.secure()
    run.assert_not_called()


def test_secure_sets_password_then_verifies() -> None:
    m = _mgr(root_password="pw")
    with (
        patch.object(m, "has_valid_credentials", side_effect=[False, True]),
        patch.object(m, "_run_sql_as_superuser") as run,
    ):
        m.secure()
    run.assert_called_once()


def test_secure_raises_when_still_unauthenticated() -> None:
    m = _mgr(root_password="pw")
    with (
        patch.object(m, "has_valid_credentials", side_effect=[False, False]),
        patch.object(m, "_run_sql_as_superuser"),
        pytest.raises(DatabaseError, match="authenticate"),
    ):
        m.secure()


def test_ensure_role_sql_creates_or_alters_with_quoting() -> None:
    sql = _mgr(admin_user="postgres", root_password="p'w")._ensure_role_sql()
    assert 'CREATE ROLE "postgres" WITH LOGIN SUPERUSER PASSWORD' in sql
    assert 'ALTER ROLE "postgres" WITH LOGIN SUPERUSER PASSWORD' in sql
    assert "'p''w'" in sql  # single quote doubled for the SQL literal


def test_has_valid_credentials_uses_pgpassword_and_tcp() -> None:
    m = _mgr(root_password="pw", host="h", port=5440, admin_user="pg")
    captured: dict = {}

    def fake_run(cmd, env=None, capture_output=None, text=None, timeout=None):
        captured["cmd"], captured["env"] = cmd, env
        captured["timeout"] = timeout
        return MagicMock(returncode=0)

    with (
        patch("pilot.managers.platform.HostPlatform.get_executable_path", return_value="/usr/bin/psql"),
        patch(f"{MODULE}.subprocess.run", side_effect=fake_run),
    ):
        assert m.has_valid_credentials() is True
    assert captured["env"]["PGPASSWORD"] == "pw"
    assert captured["env"]["PGCONNECT_TIMEOUT"] == "5"
    assert captured["timeout"] == 5
    cmd = captured["cmd"]
    assert cmd[cmd.index("-U") + 1] == "pg"
    assert cmd[cmd.index("-p") + 1] == "5440"
    assert cmd[cmd.index("-h") + 1] == "h"


def test_has_valid_credentials_false_without_psql() -> None:
    with (
        patch("pilot.managers.platform.HostPlatform.get_executable_path", return_value=None),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
    ):
        assert _mgr(root_password="pw").has_valid_credentials() is False


def test_has_valid_credentials_times_out() -> None:
    with (
        patch("pilot.managers.platform.HostPlatform.get_executable_path", return_value="/usr/bin/psql"),
        patch(
            f"{MODULE}.subprocess.run",
            side_effect=subprocess.TimeoutExpired("psql", 5),
        ),
    ):
        assert _mgr(root_password="pw").has_valid_credentials() is False


def test_start_targets_systemctl_user_on_linux() -> None:
    m = _mgr()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch(f"{BASE_MODULE}.run_command") as rc,
    ):
        m.start()
    assert rc.call_args.args[0] == ["systemctl", "--user", "start", "pilot-postgres.service"]


def test_start_targets_brew_on_macos() -> None:
    m = _mgr()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=True),
        patch.object(m, "_installed_brew_formula", return_value="postgresql@16"),
        patch(f"{BASE_MODULE}.run_command") as rc,
    ):
        m.start()
    rc.assert_called_once_with(["brew", "services", "start", "postgresql@16"])


def test_provision_orchestrates_steps_on_linux() -> None:
    m = _mgr(root_password="pw")
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(m, "install") as ins,
        patch.object(m, "_provision_user_owned") as prov,
        patch.object(m, "_wait_until_reachable"),
        patch.object(m, "secure") as sec,
    ):
        m.provision()
    ins.assert_called_once()
    prov.assert_called_once()
    sec.assert_called_once()


def test_is_provisioned_on_macos_checks_live_server_not_a_marker_file() -> None:
    """macOS provisioning state comes from the live secured server."""
    m = _mgr()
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


def test_is_unsecured_targets_own_socket_dir_on_linux() -> None:
    m = _mgr(port=5440)
    with (
        patch.object(m, "_psql", return_value="/usr/bin/psql"),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch(f"{MODULE}.subprocess.run") as run,
    ):
        m.is_unsecured()
    cmd = run.call_args[0][0]
    assert cmd[cmd.index("-h") + 1] == str(m.socket_dir)


def test_is_unsecured_ignores_trust_auth_and_checks_catalog() -> None:
    """is_unsecured checks pg_authid instead of trust-auth success."""
    m = _mgr()

    def fake_run(cmd, **kwargs):
        assert "rolpassword" in cmd[-1]
        return MagicMock(returncode=0, stdout="f\n")  # role HAS a password

    with (
        patch.object(m, "_psql", return_value="/usr/bin/psql"),
        patch(f"{MODULE}.subprocess.run", side_effect=fake_run),
    ):
        assert m.is_unsecured() is False


def test_is_unsecured_true_when_role_has_no_password() -> None:
    m = _mgr()
    with (
        patch.object(m, "_psql", return_value="/usr/bin/psql"),
        patch(f"{MODULE}.subprocess.run", return_value=MagicMock(returncode=0, stdout="t\n")),
    ):
        assert m.is_unsecured() is True


def test_is_unsecured_true_when_role_does_not_exist_yet() -> None:
    m = _mgr()
    with (
        patch.object(m, "_psql", return_value="/usr/bin/psql"),
        patch(f"{MODULE}.subprocess.run", return_value=MagicMock(returncode=0, stdout="")),
    ):
        assert m.is_unsecured() is True


def test_provision_user_owned_initialises_and_installs_unit_when_fresh(tmp_path) -> None:
    m = _mgr(port=5440)
    with (
        patch.object(type(m), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(m, "is_provisioned", return_value=False),
        patch.object(m, "_ensure_port_available"),
        patch.object(m, "is_running", return_value=False),
        patch.object(m, "_move_generated_config_into_config_dir"),
        patch.object(m, "write_memory_sizing") as write_memory_sizing,
        patch.object(m, "include_memory_sizing") as include_memory_sizing,
        patch.object(m, "_install_unit") as install_unit,
        patch.object(m, "_server_binary", side_effect=lambda name: name),
        patch(f"{MODULE}.run_command") as rc,
        patch.object(m, "enable_and_start") as enable_and_start,
    ):
        m._provision_user_owned()
    install_unit.assert_called_once()
    write_memory_sizing.assert_called_once()
    include_memory_sizing.assert_called_once()
    enable_and_start.assert_called_once()
    argv_calls = [c.args[0] for c in rc.call_args_list]
    assert any("initdb" in argv for argv in argv_calls)
    initdb_call = next(argv for argv in argv_calls if "initdb" in argv)
    assert "-D" in initdb_call
    assert "--username" not in initdb_call  # bootstrap superuser = current OS user
    assert initdb_call[-2:] == ["--auth-local=peer", "--auth-host=scram-sha-256"]


def test_move_generated_config_into_config_dir_relocates_all_three(tmp_path) -> None:
    m = _mgr()
    with patch.object(type(m), "state_dir", new_callable=PropertyMock, return_value=tmp_path):
        m.data_dir.mkdir(parents=True)
        for name in ("postgresql.conf", "pg_hba.conf", "pg_ident.conf"):
            (m.data_dir / name).write_text(f"# {name}")
        m._move_generated_config_into_config_dir()
        for name in ("pg_hba.conf", "pg_ident.conf"):
            assert not (m.data_dir / name).exists()
            assert (m.config_dir / name).read_text() == f"# {name}"

        conf = m.config_dir / "postgresql.conf"
        content = conf.read_text()
        assert content.startswith("# postgresql.conf")
        assert f"hba_file = '{m.config_dir / 'pg_hba.conf'}'" in content
        assert f"ident_file = '{m.config_dir / 'pg_ident.conf'}'" in content


def test_install_unit_uses_explicit_config_file(tmp_path) -> None:
    m = _mgr(port=5440)
    with (
        patch.object(type(m), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(m, "_server_binary", return_value="/usr/lib/postgresql/17/bin/postgres"),
        patch.object(type(m), "user_unit_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch(f"{MODULE}.run_command"),
    ):
        m._install_unit()
        content = m.unit_path.read_text()
        assert f"--config-file={m.config_dir / 'postgresql.conf'}" in content
        assert m.sizing_dependency in content
        assert m.sizing_unit_path.read_text() == m.sizing_unit_text
        assert "PYTHONPATH" not in content


def test_sizing_unit_is_added_to_an_existing_server_once(tmp_path) -> None:
    m = _mgr(port=5440)
    unit = "[Unit]\nDescription=edited\n\n[Service]\nExecStart=/usr/lib/postgresql/14/bin/postgres -p 5440\n"
    with (
        patch.object(type(m), "user_unit_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch(f"{MODULE}.run_command"),
    ):
        m.unit_path.write_text(unit)
        m.install_sizing_unit()
        m.install_sizing_unit()

        assert m.unit_path.read_text() == unit.replace("[Unit]\n", f"[Unit]\n{m.sizing_dependency}")
        assert m.sizing_unit_path.read_text() == m.sizing_unit_text


def test_a_unit_without_a_unit_section_is_refused(tmp_path) -> None:
    m = _mgr()
    with patch.object(type(m), "user_unit_dir", new_callable=PropertyMock, return_value=tmp_path):
        m.unit_path.write_text("[Service]\nType=notify\n")
        with pytest.raises(DatabaseError, match="no valid Unit section"):
            m.install_sizing_unit()
        assert not m.sizing_unit_path.exists()


def test_the_sizing_unit_runs_before_each_start_and_cannot_stop_it(tmp_path) -> None:
    root = tmp_path / "pilot 50%"
    with patch("pilot.core.server.Server.root", new_callable=PropertyMock, return_value=root):
        m = _mgr()
        text = m.sizing_unit_text

    assert "Before=pilot-postgres.service\n" in text
    assert f'Environment="PYTHONPATH={root}"'.replace("%", "%%") in text
    assert " -P -m pilot.internal.postgres_startup\n" in text
    assert "RemainAfterExit" not in text
    assert m.sizing_dependency.startswith("Wants=pilot-postgres-sizing.service\nAfter=")


def test_a_failed_sizing_at_start_is_logged_and_keeps_the_last_settings(tmp_path, caplog) -> None:
    sizing = tmp_path / "pilot-memory.conf"
    sizing.write_text("shared_buffers = 512MB\n")
    with (
        patch.object(PostgresManager, "config_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(PostgresManager, "_total_memory_mb", side_effect=DatabaseError("no memory total")),
    ):
        assert run_sizing() == 1

    assert "Could not size PostgreSQL from host memory" in caplog.text
    assert "no memory total" in caplog.text
    assert sizing.read_text() == "shared_buffers = 512MB\n"


def test_ensure_port_available_raises_when_port_taken() -> None:
    import socket as socket_module

    m = _mgr()
    with socket_module.socket(socket_module.AF_INET, socket_module.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        m.config.port = srv.getsockname()[1]
        with pytest.raises(DatabaseError, match="already in use"):
            m._ensure_port_available()


def test_ensure_port_available_passes_when_free() -> None:
    m = _mgr(port=65532)
    m._ensure_port_available()  # no raise


def test_provision_user_owned_enables_an_already_provisioned_server() -> None:
    """A retry after a pass that stopped once the unit was written still enables it at boot."""
    m = _mgr()
    with (
        patch.object(m, "is_provisioned", return_value=True),
        patch.object(m, "is_running", return_value=True),
        patch.object(m, "_install_unit") as install_unit,
        patch(f"{BASE_MODULE}.run_command") as rc,
        patch(f"{BASE_MODULE}.subprocess.run") as reset_run,
    ):
        m._provision_user_owned()
    install_unit.assert_not_called()
    reset_run.assert_not_called()
    assert rc.call_args.args[0] == ["systemctl", "--user", "enable", "--now", "pilot-postgres.service"]


def test_is_provisioned_false_when_data_dir_wiped_but_unit_still_exists(tmp_path) -> None:
    """A stale systemd unit outliving a deleted state dir must not look provisioned."""
    m = _mgr()
    with (
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch.object(type(m), "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch(f"{BASE_MODULE}.UserOwnedDBManager.is_provisioned", return_value=True),
    ):
        assert m.is_provisioned() is False


def test_provision_user_owned_resets_failed_state_before_restarting_stopped_unit() -> None:
    m = _mgr()
    with (
        patch.object(m, "is_provisioned", return_value=True),
        patch.object(m, "is_running", return_value=False),
        patch(f"{BASE_MODULE}.run_command") as rc,
        patch(f"{BASE_MODULE}.subprocess.run") as reset_run,
    ):
        m._provision_user_owned()
    reset_run.assert_called_once()
    assert reset_run.call_args.args[0] == ["systemctl", "--user", "reset-failed", "pilot-postgres.service"]
    assert rc.call_args.args[0] == ["systemctl", "--user", "enable", "--now", "pilot-postgres.service"]


def test_run_sql_as_superuser_uses_local_psql() -> None:
    m = _mgr(port=5440)
    with (
        patch.object(m, "_psql", return_value="/usr/bin/psql"),
        patch(f"{MODULE}.subprocess.run") as run,
    ):
        m._run_sql_as_superuser("SELECT 1;")
    cmd = run.call_args[0][0]
    assert cmd[0] == "/usr/bin/psql"
    assert "sudo" not in cmd
    assert cmd[cmd.index("-p") + 1] == "5440"


def test_run_sql_as_superuser_targets_own_socket_dir_on_linux() -> None:
    m = _mgr(port=5440)
    with (
        patch.object(m, "_psql", return_value="/usr/bin/psql"),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=False),
        patch(f"{MODULE}.subprocess.run") as run,
    ):
        m._run_sql_as_superuser("SELECT 1;")
    cmd = run.call_args[0][0]
    assert cmd[cmd.index("-h") + 1] == str(m.socket_dir)


def test_run_sql_as_superuser_uses_default_socket_on_macos() -> None:
    m = _mgr(port=5440)
    with (
        patch.object(m, "_psql", return_value="/usr/bin/psql"),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=True),
        patch(f"{MODULE}.subprocess.run") as run,
    ):
        m._run_sql_as_superuser("SELECT 1;")
    cmd = run.call_args[0][0]
    assert "-h" not in cmd


def test_server_binary_prefers_path() -> None:
    with patch("pilot.managers.platform.HostPlatform.get_executable_path", return_value="/usr/bin/initdb"):
        assert _mgr()._server_binary("initdb") == "/usr/bin/initdb"


def test_server_binary_falls_back_to_newest_debian_versioned_dir(tmp_path) -> None:
    for version in ("9.6", "16", "17"):
        bin_dir = tmp_path / version / "bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "initdb").touch()
    with (
        patch("pilot.managers.platform.HostPlatform.get_executable_path", return_value=None),
        patch.object(PostgresManager, "debian_postgres_root", tmp_path),
    ):
        assert _mgr()._server_binary("initdb") == str(tmp_path / "17" / "bin" / "initdb")


def test_server_binary_returns_bare_name_when_missing(tmp_path) -> None:
    with (
        patch("pilot.managers.platform.HostPlatform.get_executable_path", return_value=None),
        patch.object(PostgresManager, "debian_postgres_root", tmp_path / "missing"),
    ):
        assert _mgr()._server_binary("initdb") == "initdb"


def test_install_unit_execstart_uses_resolved_postgres_binary(tmp_path) -> None:
    m = _mgr(port=5440)
    with (
        patch.object(
            type(m),
            "unit_path",
            new_callable=PropertyMock,
            return_value=tmp_path / "pilot-postgres.service",
        ),
        patch.object(m, "_server_binary", return_value="/usr/lib/postgresql/17/bin/postgres"),
        patch.object(type(m), "user_unit_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch(f"{MODULE}.run_command"),
    ):
        m._install_unit()
    content = (tmp_path / "pilot-postgres.service").read_text()
    assert "ExecStart=/usr/lib/postgresql/17/bin/postgres " in content
    assert "Type=notify\nTimeoutStartSec=infinity\n" in content and "Type=simple" not in content


def test_install_unit_pins_unix_socket_directories_to_owned_dir(tmp_path) -> None:
    m = _mgr(port=5440)
    with (
        patch.object(
            type(m),
            "unit_path",
            new_callable=PropertyMock,
            return_value=tmp_path / "pilot-postgres.service",
        ),
        patch.object(type(m), "user_unit_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch(
            "pilot.managers.platform.HostPlatform.get_executable_path",
            return_value="/usr/lib/postgresql/bin/postgres",
        ),
        patch(f"{MODULE}.run_command"),
    ):
        m._install_unit()
    content = (tmp_path / "pilot-postgres.service").read_text()
    assert f"unix_socket_directories={m.socket_dir}" in content


def test_provision_user_owned_creates_socket_dir(tmp_path) -> None:
    m = _mgr(port=5440)
    with (
        patch.object(type(m), "data_dir", new_callable=PropertyMock, return_value=tmp_path / "data"),
        patch.object(type(m), "socket_dir", new_callable=PropertyMock, return_value=tmp_path / "run"),
        patch.object(m, "is_provisioned", return_value=False),
        patch.object(m, "_ensure_port_available"),
        patch.object(m, "is_running", return_value=False),
        patch.object(m, "_move_generated_config_into_config_dir"),
        patch.object(m, "write_memory_sizing"),
        patch.object(m, "include_memory_sizing"),
        patch.object(m, "_install_unit"),
        patch.object(m, "enable_and_start"),
        patch(f"{MODULE}.run_command"),
    ):
        m._provision_user_owned()
    assert (tmp_path / "run").is_dir()


@pytest.mark.parametrize("name", ["psql", "pg_dump"])
def test_client_binary_resolves_versioned_homebrew_install(tmp_path, name) -> None:
    binary = tmp_path / "bin" / name
    binary.parent.mkdir()
    binary.touch()
    with (
        patch("pilot.managers.platform.HostPlatform.get_executable_path", return_value=None),
        patch("pilot.managers.platform.HostPlatform.is_macos", new_callable=PropertyMock, return_value=True),
        patch(f"{MODULE}.subprocess.run", return_value=MagicMock(returncode=0, stdout=str(tmp_path))),
    ):
        assert _mgr().client_binary(name) == str(binary)


@pytest.mark.parametrize(("limit", "total"), [(2048, 2048), (16384, 8192), (None, 8192)])
def test_a_cgroup_limit_below_host_memory_caps_postgres_sizing(limit: int | None, total: int) -> None:
    with (
        patch("os.sysconf", side_effect=lambda name: {"SC_PHYS_PAGES": 2097152, "SC_PAGE_SIZE": 4096}[name]),
        patch(f"{MODULE}.container_memory_limit_mb", return_value=limit),
    ):
        assert _mgr().memory_mb == total
