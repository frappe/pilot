from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from admin.backend.internal.jwks_cache import JwksCache
from admin.backend.internal.session import Session
from pilot.config.bench import BenchConfig
from pilot.config.common import CommonConfig
from pilot.core.bench import Bench
from pilot.internal.patch_state import is_applied, mark_applied
from pilot.patches import rotate_image_secrets
from pilot.patches.rotate_jwt_secrets_again import PATCH_NAME, run
from tests.pilot.integrations.test_central_client import _bench
from tests.pilot.integrations.test_central_metadata import _awaiting_bench


@pytest.fixture(autouse=True)
def mariadb_manager():
    """Keep the patch from changing a real MariaDB on the machine running the tests."""
    with patch("pilot.managers.database.mariadb.MariaDBManager") as manager_class:
        yield manager_class.return_value


@pytest.fixture(autouse=True)
def retire_later():
    """Keep the patch from starting a real systemd timer."""
    with patch("pilot.integrations.central.metadata.retire_image_database_users_later") as retire:
        yield retire


def _site_with_token(bench) -> tuple[str, Path]:
    token = Session(bench).issue_pilot_token("site.local")
    site_config = bench.sites_path / "site.local" / "site_config.json"
    site_config.parent.mkdir(parents=True)
    site_config.write_text(json.dumps({"db_name": "_site", "db_password": "old", "pilot_auth_token": token}))
    return token, site_config


def test_a_central_bench_gets_new_secrets_once(tmp_path: Path, mariadb_manager, retire_later) -> None:
    bench = _awaiting_bench(tmp_path)
    mark_applied(bench.path, rotate_image_secrets.PATCH_NAME)
    old_token, site_config = _site_with_token(bench)
    old_session, _ = Session(bench).issue_session_token()
    old_secret = BenchConfig.read(bench.path).admin.jwt_secret
    cache = bench.path.parent / JwksCache.FILENAME
    cache.write_text("{}")

    run(bench.path.parent)

    rotated = Bench(bench.path)
    config = json.loads(site_config.read_text())
    assert rotated.config.admin.jwt_secret != old_secret
    assert Session(rotated).verify_token(old_token) is None
    assert Session(rotated).verify_token(old_session) is None
    assert Session(rotated).verify_token(config["pilot_auth_token"])["site"] == "site.local"
    assert config["db_password"] != "old"
    assert config["retiring_db_user"] == "_site"
    mariadb_manager.create_site_user.assert_called_once_with(
        config["db_user"], config["db_password"], "_site", like="_site"
    )
    mariadb_manager.drop_user.assert_not_called()
    retire_later.assert_called_once()
    assert not cache.exists()
    assert is_applied(bench.path, PATCH_NAME)

    run(bench.path.parent)

    assert Bench(bench.path).config.admin.jwt_secret == rotated.config.admin.jwt_secret
    assert json.loads(site_config.read_text()) == config
    retire_later.assert_called_once()


def test_a_site_still_retiring_a_user_is_reported(tmp_path: Path, mariadb_manager, capsys) -> None:
    bench = _awaiting_bench(tmp_path)
    _, site_config = _site_with_token(bench)
    config = json.loads(site_config.read_text())
    site_config.write_text(json.dumps({**config, "db_user": "_site_1a2b", "retiring_db_user": "_site"}))

    run(bench.path.parent)

    mariadb_manager.create_site_user.assert_not_called()
    assert "Site 'site.local' was not rotated" in capsys.readouterr().out


def test_a_database_pilot_does_not_manage_keeps_its_users(
    tmp_path: Path, mariadb_manager, retire_later, capsys
) -> None:
    bench = _awaiting_bench(tmp_path)
    with CommonConfig.open(bench.path.parent) as common:
        common.mariadb.existing = True
    old_token, site_config = _site_with_token(bench)

    run(bench.path.parent)

    config = json.loads(site_config.read_text())
    assert config["pilot_auth_token"] != old_token
    assert config["db_password"] == "old"
    mariadb_manager.create_site_user.assert_not_called()
    retire_later.assert_not_called()
    assert "keeps its site database passwords" in capsys.readouterr().out


def test_a_bench_central_does_not_manage_keeps_its_secret(tmp_path: Path, retire_later) -> None:
    bench = _bench(tmp_path)
    secret = Session(bench).ensure_jwt_secret()
    cache = bench.path.parent / JwksCache.FILENAME
    cache.write_text("{}")

    run(bench.path.parent)

    assert BenchConfig.read(bench.path).admin.jwt_secret == secret
    assert cache.exists()
    assert is_applied(bench.path, PATCH_NAME)
    retire_later.assert_not_called()
