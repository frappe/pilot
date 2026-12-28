import json
from unittest.mock import PropertyMock, patch

import pytest

from pilot.config import PostgresConfig
from pilot.managers.database.postgres import PostgresManager
from pilot.patches.require_postgres_passwords import get_site_logins, require_passwords

INITDB_LINES = (
    "# trust is a method\n"
    "local   all             all                                     trust\n"
    "host    all             all             127.0.0.1/32            trust\n"
    "host    replication     all             ::1/128                 trust\n"
)


@pytest.fixture
def manager(tmp_path):
    manager = PostgresManager(PostgresConfig(root_password="root"))
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "pg_hba.conf").write_text(INITDB_LINES)
    with (
        patch.object(PostgresManager, "state_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch("pilot.managers.database.postgres.run_command"),
        patch("pilot.managers.database.postgres.time.sleep"),
    ):
        yield manager


def test_the_server_asks_for_passwords_when_every_login_works(manager):
    with patch.object(PostgresManager, "has_valid_login", return_value=True):
        require_passwords(manager, {"a.local": ("_a", "pw", "_a")})

    methods = [line.split()[-1] for line in manager.host_access_path.read_text().splitlines()[1:]]
    assert methods == ["peer", "scram-sha-256", "scram-sha-256"]
    assert not manager.is_password_optional


def test_a_login_that_would_stop_keeps_the_old_file(manager, capsys):
    with patch.object(PostgresManager, "has_valid_login", side_effect=lambda user, *_: user != "_b"):
        require_passwords(manager, {"a.local": ("_a", "pw", "_a"), "b.local": ("_b", "old", "_b")})

    assert manager.host_access_path.read_text() == INITDB_LINES
    assert "b.local" in capsys.readouterr().out


def test_site_logins_come_from_postgres_sites_on_this_port(tmp_path):
    sites = {
        "pg.local": {"db_type": "postgres", "db_name": "_pg", "db_password": "pw"},
        "other.local": {"db_type": "postgres", "db_name": "_o", "db_password": "pw", "db_port": 6000},
        "maria.local": {"db_name": "_m", "db_password": "pw"},
    }
    for name, config in sites.items():
        (tmp_path / "bench" / "sites" / name).mkdir(parents=True)
        (tmp_path / "bench" / "sites" / name / "site_config.json").write_text(json.dumps(config))

    assert get_site_logins(tmp_path, 5450) == {"pg.local": ("_pg", "pw", "_pg")}
