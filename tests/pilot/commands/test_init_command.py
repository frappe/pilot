from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from pilot.commands.bench.initialize import InitCommand
from pilot.config import BenchConfig
from pilot.core.bench import Bench
from pilot.core.bench.initializer import BenchInitializer
from pilot.exceptions import BenchError
from tests.pilot.commands.test_commands import make_bench


def _initializer() -> BenchInitializer:
    return BenchInitializer(MagicMock())


def test_provisions_a_pilot_owned_server() -> None:
    manager = MagicMock()
    manager.config.existing = False

    _initializer()._provision_or_verify(manager, "MariaDB")

    manager.provision.assert_called_once()
    manager.has_valid_credentials.assert_not_called()


def test_verifies_credentials_for_an_existing_server_without_provisioning() -> None:
    manager = MagicMock()
    manager.config.existing = True
    manager.has_valid_credentials.return_value = True

    _initializer()._provision_or_verify(manager, "MariaDB")

    manager.provision.assert_not_called()
    manager.has_valid_credentials.assert_called_once()


def test_raises_when_existing_credentials_are_wrong() -> None:
    manager = MagicMock()
    manager.config.existing = True
    manager.config.host = "db.example.com"
    manager.config.port = 3306
    manager.config.admin_user = "admin"
    manager.has_valid_credentials.return_value = False

    with pytest.raises(BenchError, match=r"db\.example\.com"):
        _initializer()._provision_or_verify(manager, "MariaDB")

    manager.provision.assert_not_called()


@pytest.mark.parametrize(
    ("remote", "port"),
    [
        pytest.param(False, 3311, id="local-takes-a-free-port"),
        pytest.param(True, 3306, id="remote-keeps-its-port"),
    ],
)
def test_ensure_database_credentials_generates_for_a_fresh_server(remote: bool, port: int) -> None:
    bench = MagicMock()
    bench.config.db_type = "mariadb"
    bench.config.mariadb.existing = False
    bench.config.mariadb.remote = remote
    bench.config.mariadb.unassigned = False
    bench.config.mariadb.root_password = ""
    bench.config.mariadb.port = 3306

    with patch("pilot.internal.host_resources.LocalPort.get_first_free", return_value=3311):
        BenchInitializer(bench)._ensure_database_credentials()

    assert bench.config.mariadb.root_password
    assert bench.config.mariadb.port == port
    bench.config.write.assert_called_once_with(bench.path)


def test_ensure_database_credentials_skips_when_already_set() -> None:
    bench = MagicMock()
    bench.config.db_type = "mariadb"
    bench.config.mariadb.existing = False
    bench.config.mariadb.root_password = "already-set"

    BenchInitializer(bench)._ensure_database_credentials()

    bench.config.write.assert_not_called()


def test_ensure_database_credentials_skips_for_an_existing_server() -> None:
    bench = MagicMock()
    bench.config.db_type = "mariadb"
    bench.config.mariadb.existing = True
    bench.config.mariadb.root_password = ""

    BenchInitializer(bench)._ensure_database_credentials()

    bench.config.write.assert_not_called()


def test_an_unassigned_host_gets_no_credentials_and_no_server() -> None:
    bench = MagicMock()
    bench.config.db_type = "mariadb"
    bench.config.mariadb.existing = False
    bench.config.mariadb.unassigned = True
    bench.config.mariadb.root_password = ""
    bench.config.mariadb.port = 3310
    initializer = BenchInitializer(bench)

    with (
        patch("pilot.internal.host_resources.LocalPort.get_first_free") as get_first_free,
        patch.object(BenchInitializer, "_provision_or_verify") as provision_or_verify,
        patch.object(BenchInitializer, "_install_build_headers"),
        patch("pilot.managers.redis.RedisManager"),
        patch("pilot.managers.environment.PythonEnvManager"),
        patch("pilot.managers.packages.get_package_manager"),
    ):
        initializer._ensure_database_credentials()
        initializer._install_system_packages()

    get_first_free.assert_not_called()
    provision_or_verify.assert_not_called()
    assert (bench.config.mariadb.root_password, bench.config.mariadb.port) == ("", 3310)
    bench.config.write.assert_not_called()


def test_benches_on_a_host_already_on_a_database_vm_use_it_without_a_local_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`pilot setup remote-database` ran before `pilot new`. Each init takes over the remote server again, which
    changes nothing while the admin account already logs in."""
    import json

    from pilot.commands.bench.create import NewCommand
    from pilot.config import MariaDBConfig
    from pilot.config.common import CommonConfig
    from pilot.managers.database.remote_mariadb import RemoteMariaDBManager

    benches_dir = tmp_path / "benches"
    benches_dir.mkdir()
    remote = MariaDBConfig(
        host="fdaa::3",
        port=3306,
        admin_user="pilot",
        root_password="secret",
        remote=True,
        agent_token="token",
    )
    CommonConfig(mariadb=remote).write(benches_dir)
    agent = MagicMock()
    monkeypatch.setattr(RemoteMariaDBManager, "agent", agent)
    monkeypatch.setattr(RemoteMariaDBManager, "state_dir", tmp_path / "mariadb-remote")
    takeovers: list[str] = []
    monkeypatch.setattr(
        RemoteMariaDBManager,
        "get_health",
        lambda self: takeovers.append(self.config.host) or {"is_provisioned": True, "version": [11, 8]},
    )
    monkeypatch.setattr(RemoteMariaDBManager, "has_valid_credentials", lambda self, password=None: True)
    monkeypatch.setattr(BenchInitializer, "_install_build_headers", lambda self, pkg: None)
    monkeypatch.setattr("pilot.managers.redis.RedisManager.install", lambda self: None)
    monkeypatch.setattr("pilot.managers.environment.PythonEnvManager.ensure_python", lambda self: None)
    monkeypatch.setattr("pilot.managers.packages.get_package_manager", MagicMock)
    monkeypatch.setattr("pilot.internal.host_resources.LocalPort.is_listening", property(lambda self: False))
    monkeypatch.setattr("builtins.input", lambda _: "")

    for name in ("first", "second"):
        NewCommand(target_directory=benches_dir / name, bench_name=name).run()
        initializer = BenchInitializer(Bench(benches_dir / name))
        initializer._ensure_database_credentials()
        initializer._install_system_packages()
        initializer._create_bench_structure()

        common_site_config = json.loads(
            (benches_dir / name / "sites" / "common_site_config.json").read_text()
        )
        assert (common_site_config["db_host"], common_site_config["db_port"]) == ("fdaa::3", 3306)

    assert CommonConfig.read(benches_dir).mariadb == remote
    assert takeovers == ["fdaa::3", "fdaa::3"]
    agent.grant_admin.assert_not_called()


def test_ensure_database_credentials_skips_sqlite() -> None:
    bench = MagicMock()
    bench.config.db_type = "sqlite"

    BenchInitializer(bench)._ensure_database_credentials()

    bench.config.write.assert_not_called()


def test_no_dev_persists_the_opt_out_before_initialising(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    bench.config.write(tmp_path)

    with patch.object(Bench, "initialize") as initialize:
        InitCommand(bench=bench, no_dev=True).run()

    initialize.assert_called_once()
    assert BenchConfig.read(tmp_path).install_dev_extra is False


def test_init_keeps_the_dev_extra_by_default(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    bench.config.write(tmp_path)

    with patch.object(Bench, "initialize"):
        InitCommand(bench=bench).run()

    assert BenchConfig.read(tmp_path).install_dev_extra is True


def test_commit_pins_the_framework_app_on_its_branch(tmp_path: Path) -> None:
    from pilot.core.app import App

    bench = make_bench(tmp_path)
    commit = "4515014c87ece6cb20ee91d2cfb121c5cbd1ff4a"

    with (
        patch.object(App, "clone") as clone,
        patch.object(App, "checkout_commit") as checkout_commit,
        patch.object(Bench, "write_apps_txt"),
    ):
        BenchInitializer(bench, commit)._install_framework_apps(MagicMock(), lambda message: None)

    clone.assert_called_once_with()
    checkout_commit.assert_called_once_with(commit)
    assert bench.config.framework_app.branch == "version-16"


def test_new_bench_enables_server_scripts_unless_set_by_hand(tmp_path) -> None:
    import json

    bench = make_bench(tmp_path)
    bench.sites_path.mkdir(parents=True)
    config_path = bench.sites_path / "common_site_config.json"

    BenchInitializer(bench)._create_bench_structure()
    assert json.loads(config_path.read_text())["server_script_enabled"] is True

    config_path.write_text(json.dumps({"server_script_enabled": False}))
    BenchInitializer(bench)._create_bench_structure()
    assert json.loads(config_path.read_text())["server_script_enabled"] is False


def _initialize_until_the_virtualenv_fails(bench: Bench) -> None:
    def create_env_then_fail(initializer: BenchInitializer, python_env_manager: object) -> None:
        (bench.path / "env" / "bin").mkdir(parents=True, exist_ok=True)
        raise BenchError("could not install dependencies")

    with (
        patch.object(BenchInitializer, "_ensure_admin_password"),
        patch.object(BenchInitializer, "_ensure_database_credentials"),
        patch.object(BenchInitializer, "_install_system_packages"),
        patch.object(BenchInitializer, "_create_virtualenv", create_env_then_fail),
        pytest.raises(BenchError, match="could not install dependencies"),
    ):
        bench.initialize()


def test_failed_first_initialization_removes_the_folders_it_created(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    bench.config.write(tmp_path)

    _initialize_until_the_virtualenv_fails(bench)

    assert [path.name for path in tmp_path.iterdir() if path.is_dir()] == []
    assert (tmp_path / "bench.toml").is_file()


def test_failed_initialization_keeps_folders_from_an_earlier_run(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    bench.config.write(tmp_path)
    (tmp_path / "apps" / "frappe").mkdir(parents=True)
    (tmp_path / "sites" / "other.localhost").mkdir(parents=True)
    (tmp_path / "env" / "bin").mkdir(parents=True)

    _initialize_until_the_virtualenv_fails(bench)

    assert (tmp_path / "apps" / "frappe").is_dir()
    assert (tmp_path / "sites" / "other.localhost").is_dir()
    assert (tmp_path / "env" / "bin").is_dir()
    assert not (tmp_path / "logs").exists()


def test_a_failed_init_keeps_the_task_records(tmp_path: Path) -> None:
    """The wizard runs init as a task; deleting `tasks/` cut its event stream ("Lost connection")."""
    bench = make_bench(tmp_path)
    record = bench.path / "tasks" / "20261015-000000-abcdef" / "meta.json"
    record.parent.mkdir(parents=True)
    record.write_text("{}")
    initializer = BenchInitializer(bench)

    def create_structure_then_fail(on_progress) -> None:
        initializer._create_bench_structure()
        raise BenchError("clone failed")

    with patch.object(initializer, "_run_steps", create_structure_then_fail), pytest.raises(BenchError):
        initializer.run()

    assert record.exists()
    assert not bench.apps_path.exists()


def test_failed_init_preserves_existing_bench_data(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    records = [bench.sites_path / "test.local" / "site_config.json", bench.apps_path / "custom" / "data"]
    for record in records:
        record.parent.mkdir(parents=True)
        record.write_text("preserve me")
    initializer = BenchInitializer(bench)

    def create_structure_then_fail(on_progress) -> None:
        initializer._create_bench_structure()
        raise BenchError("install failed")

    with patch.object(initializer, "_run_steps", create_structure_then_fail), pytest.raises(BenchError):
        initializer.run()

    assert all(record.read_text() == "preserve me" for record in records)


def test_interrupted_init_does_not_publish_a_partial_environment(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    bench.config.write(bench.path)
    initializer = BenchInitializer(bench)

    def create_environment_then_interrupt(on_progress) -> None:
        bench.python.parent.mkdir(parents=True)
        bench.python.touch()
        raise KeyboardInterrupt

    with (
        patch.object(initializer, "_run_steps", create_environment_then_interrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        initializer.run()

    assert bench.python.exists()
    assert not Bench(bench.path).is_initialized
    with patch.object(initializer, "_run_steps"):
        initializer.run()
    assert Bench(bench.path).is_initialized


def test_init_builds_the_framework_assets(tmp_path: Path) -> None:
    """A get-app before the first new-site links `sites/assets/frappe` without building it."""
    bench = make_bench(tmp_path)
    initializer = BenchInitializer(bench)
    steps = [
        "_ensure_admin_password",
        "_ensure_database_credentials",
        "_install_system_packages",
        "_create_bench_structure",
        "_create_virtualenv",
        "_install_framework_apps",
        "_configure_redis",
        "_ensure_admin_frontend",
        "_generate_process_config",
    ]
    with (
        patch.multiple(initializer, **{step: MagicMock() for step in steps}),
        patch.object(bench.config, "validate"),
        patch("pilot.managers.environment.PythonEnvManager") as python_env_manager,
    ):
        initializer._run_steps(lambda message: None)

    built_app = python_env_manager.return_value.build_assets_for_app.call_args.args[0]
    assert built_app.config.name == bench.config.framework_app.name


@pytest.mark.parametrize("admin_enabled", [True, False])
def test_init_prepares_the_admin_frontend_only_for_an_enabled_admin(
    tmp_path: Path, admin_enabled: bool
) -> None:
    bench = make_bench(tmp_path)
    bench.config.admin.enabled = admin_enabled
    initializer = BenchInitializer(bench)
    steps = [
        "_ensure_admin_password",
        "_ensure_database_credentials",
        "_install_system_packages",
        "_create_bench_structure",
        "_create_virtualenv",
        "_install_framework_apps",
        "_build_framework_assets",
        "_configure_redis",
        "_ensure_admin_frontend",
        "_generate_process_config",
    ]
    mocks = {step: MagicMock() for step in steps}
    with (
        patch.multiple(initializer, **mocks),
        patch.object(bench.config, "validate"),
        patch("pilot.managers.environment.PythonEnvManager"),
    ):
        initializer._run_steps(lambda message: None)

    assert mocks["_ensure_admin_frontend"].called is admin_enabled
    mocks["_generate_process_config"].assert_called_once()


def test_skip_frontend_refuses_a_production_bench() -> None:
    bench = MagicMock()
    bench.config.production.enabled = True
    with pytest.raises(BenchError, match="production bench"):
        BenchInitializer(bench, skip_frontend=True).run(lambda _: None)
