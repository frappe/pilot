import json
from unittest.mock import call, patch

import pytest

from pilot.config import BenchConfig
from pilot.core.bench import Bench


def _site(tmp_path):
    root = tmp_path / "benches/dev"
    root.mkdir(parents=True)
    BenchConfig.default("dev", benches_root=root.parent).write(root)
    bench = Bench(root)
    bench.create_directories()
    site = bench.site("site.local")
    site.path.mkdir(parents=True)
    (site.path / "site_config.json").write_text(json.dumps({"db_name": "_site", "db_password": "image"}))
    return site


def test_rotating_saves_the_password_the_database_user_was_given(tmp_path) -> None:
    site = _site(tmp_path)

    with patch("pilot.managers.database.mariadb.MariaDBManager.set_user_password") as set_password:
        site.rotate_database_password()

    saved = site.config_file.read()["db_password"]
    assert saved != "image"
    set_password.assert_called_once_with("_site", saved)


def test_a_failed_save_gives_the_database_user_its_old_password_back(tmp_path) -> None:
    site = _site(tmp_path)

    with (
        patch("pilot.managers.database.mariadb.MariaDBManager.set_user_password") as set_password,
        patch("pilot.core.site.config.file.SiteConfigFile.set_values", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        site.rotate_database_password()

    new_password = set_password.call_args_list[0].args[1]
    assert set_password.call_args_list == [call("_site", new_password), call("_site", "image")]
    assert site.config_file.read()["db_password"] == "image"
