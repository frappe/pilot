from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from pilot.config.bench import BenchConfig
from pilot.config.common import CommonConfig
from pilot.core.bench import Bench
from pilot.internal.patch_state import is_applied
from pilot.patches.rotate_image_secrets import PATCH_NAME, run
from tests.pilot.integrations.test_central_client import _bench
from tests.pilot.integrations.test_central_metadata import _awaiting_bench


@pytest.fixture(autouse=True)
def mariadb_manager():
    """Keep the patch from changing a real MariaDB on the machine running the tests."""
    with (
        patch("pilot.managers.database.mariadb.MariaDBManager") as manager_class,
        patch("pilot.integrations.central.metadata.retire_image_database_users_later"),
    ):
        yield manager_class


@pytest.fixture(autouse=True)
def site_passwords():
    """Keep the patch from changing a real site on the machine running the tests."""
    with patch("pilot.core.site.commands.SiteCommands.set_admin_password", autospec=True) as set_password:
        yield set_password


def _image_site(bench) -> tuple[str, Path]:
    """A site holding the Pilot token its image was built with."""
    from admin.backend.internal.session import Session

    token = Session(bench).issue_pilot_token("site.local")
    site_config = bench.sites_path / "site.local" / "site_config.json"
    site_config.parent.mkdir(parents=True)
    site_config.write_text(
        json.dumps({"db_name": "_site", "db_password": "image", "pilot_auth_token": token})
    )
    return token, site_config


def test_a_central_bench_gets_its_own_secrets_once(tmp_path: Path, site_passwords, mariadb_manager) -> None:
    from admin.backend.internal.session import Session
    from pilot.integrations.central import metadata

    bench = _awaiting_bench(tmp_path)
    with BenchConfig.open(bench.path) as config:
        config.admin.set_password("image-password")
    image_token, site_config = _image_site(bench)
    image_secret = BenchConfig.read(bench.path).admin.jwt_secret

    run(bench.path.parent)

    rotated = Bench(bench.path)
    token = json.loads(site_config.read_text())["pilot_auth_token"]
    assert rotated.config.admin.jwt_secret != image_secret
    assert Session(rotated).verify_token(image_token) is None
    assert Session(rotated).verify_token(token)["site"] == "site.local"
    mariadb_manager.return_value.rotate_root_password.assert_called_once_with(bench.path.parent)
    mariadb_manager.return_value.create_site_user.assert_called_once()
    assert json.loads(site_config.read_text())["retiring_db_user"] == "_site"
    metadata.retire_image_database_users_later.assert_called_once()
    assert not rotated.config.admin.verify_password("image-password")
    site_passwords.assert_called_once()
    assert is_applied(bench.path, PATCH_NAME)

    run(bench.path.parent)

    assert Bench(bench.path).config.admin.jwt_secret == rotated.config.admin.jwt_secret
    site_passwords.assert_called_once()


def test_a_bench_central_does_not_manage_keeps_its_secrets(tmp_path: Path, site_passwords) -> None:
    from admin.backend.internal.session import Session

    bench = _bench(tmp_path)
    secret = Session(bench).ensure_jwt_secret()

    run(bench.path.parent)

    assert BenchConfig.read(bench.path).admin.jwt_secret == secret
    assert CommonConfig.read(bench.path.parent).mariadb.root_password == "root"
    site_passwords.assert_not_called()
    assert is_applied(bench.path, PATCH_NAME)
