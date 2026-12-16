import json
from unittest.mock import patch

import pytest

from pilot.config import BenchConfig
from pilot.core.bench import Bench


@pytest.fixture
def manager():
    with patch("pilot.managers.database.mariadb.MariaDBManager") as manager_class:
        yield manager_class.return_value


def _site(tmp_path, **config):
    root = tmp_path / "benches/dev"
    root.mkdir(parents=True)
    BenchConfig.default("dev", benches_root=root.parent).write(root)
    bench = Bench(root)
    bench.create_directories()
    site = bench.site("site.local")
    site.path.mkdir(parents=True)
    (site.path / "site_config.json").write_text(
        json.dumps({"db_name": "_site", "db_password": "image", **config})
    )
    return site


def test_rotating_moves_the_site_to_a_new_user_and_keeps_the_old_one_retiring(tmp_path, manager) -> None:
    site = _site(tmp_path)

    site.rotate_database_user()

    config = site.config_file.read()
    assert config["db_user"].startswith("_site_")
    assert config["db_password"] != "image"
    assert config["retiring_db_user"] == "_site"
    manager.create_site_user.assert_called_once_with(
        config["db_user"], config["db_password"], "_site", like="_site"
    )
    manager.drop_user.assert_not_called()


def test_a_site_still_retiring_a_user_is_not_rotated_again(tmp_path, manager) -> None:
    site = _site(tmp_path, db_user="_site_1a2b", retiring_db_user="_site")

    site.rotate_database_user()

    manager.create_site_user.assert_not_called()
    assert site.config_file.read()["db_user"] == "_site_1a2b"


def test_a_failed_save_drops_the_new_user(tmp_path, manager) -> None:
    site = _site(tmp_path)

    with (
        patch("pilot.core.site.config.file.SiteConfigFile.set_values", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        site.rotate_database_user()

    manager.drop_user.assert_called_once_with(manager.create_site_user.call_args.args[0])
    assert site.config_file.read() == {"db_name": "_site", "db_password": "image"}


def test_retiring_drops_the_old_user(tmp_path, manager) -> None:
    site = _site(tmp_path, db_user="_site_1a2b", retiring_db_user="_site")

    site.retire_database_user()

    manager.drop_user.assert_called_once_with("_site")
    assert site.config_file.read() == {"db_name": "_site", "db_password": "image", "db_user": "_site_1a2b"}


def test_retiring_never_drops_the_user_the_site_connects_as(tmp_path, manager) -> None:
    site = _site(tmp_path, retiring_db_user="_site")

    site.retire_database_user()

    manager.drop_user.assert_not_called()
    assert "retiring_db_user" not in site.config_file.read()


def test_the_old_users_are_dropped_from_a_transient_timer(tmp_path) -> None:
    from pilot.core.server import Server
    from pilot.integrations.central.metadata import retire_image_database_users_later
    from pilot.managers.environment import AdminEnvManager

    site = _site(tmp_path)

    with patch("pilot.internal.command.run_command") as run:
        retire_image_database_users_later(site.bench)

    root = Server().root
    assert run.call_args.args[0] == [
        "systemd-run",
        "--user",
        "--quiet",
        "--collect",
        "--on-active=120",
        f"--working-directory={root}",
        f"--setenv=PYTHONPATH={root}",
        str(AdminEnvManager(root).python),
        "-m",
        "pilot.integrations.central.retire_database_users",
        str(site.bench.path),
    ]
