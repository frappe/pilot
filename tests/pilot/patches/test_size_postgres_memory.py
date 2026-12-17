from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from unittest.mock import PropertyMock, patch

import pytest

from pilot.exceptions import DatabaseError
from pilot.managers.database import PostgresManager
from pilot.managers.platform import HostPlatform
from pilot.patches.size_postgres_memory import run

_TOML = """[bench]
name = "{name}"
python = "3.14"
db_type = "{db_type}"
"""


def _bench(root: Path, name: str, db_type: str) -> None:
    (root / name).mkdir(parents=True)
    (root / name / "bench.toml").write_text(_TOML.format(name=name, db_type=db_type))


@contextmanager
def _host(
    tmp_path: Path, conf: str = "max_connections = 100\n", is_linux: bool = True, is_provisioned: bool = True
):
    """A Linux host whose PostgreSQL config folder is `tmp_path / "config"`."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "postgresql.conf").write_text(conf)
    with (
        patch.object(HostPlatform, "is_linux", new_callable=PropertyMock, return_value=is_linux),
        patch.object(PostgresManager, "is_provisioned", return_value=is_provisioned),
        patch.object(PostgresManager, "config_dir", new_callable=PropertyMock, return_value=config_dir),
        patch.object(PostgresManager, "_total_memory_mb", return_value=8192),
        patch.object(PostgresManager, "install_sizing_unit") as install_sizing_unit,
    ):
        yield config_dir, install_sizing_unit


def test_benches_on_pilots_postgres_size_it_once(tmp_path: Path) -> None:
    root = tmp_path / "benches"
    _bench(root, "one", "postgres")
    _bench(root, "two", "postgres")
    _bench(root, "three", "mariadb")

    with _host(tmp_path) as (config_dir, install_sizing_unit):
        run(root)
        run(root)

    assert (config_dir / "pilot-memory.conf").is_file()
    assert (config_dir / "postgresql.conf").read_text().count("include_if_exists") == 1
    install_sizing_unit.assert_called_once()


def test_a_hand_tuned_server_is_left_alone(tmp_path: Path) -> None:
    root = tmp_path / "benches"
    _bench(root, "one", "postgres")

    with _host(tmp_path, conf="max_connections = 500\n") as (config_dir, install_sizing_unit):
        run(root)

    assert (config_dir / "postgresql.conf").read_text() == "max_connections = 500\n"
    install_sizing_unit.assert_not_called()


def test_an_existing_server_is_left_alone(tmp_path: Path) -> None:
    root = tmp_path / "benches"
    _bench(root, "one", "postgres")
    (root / "common_config.toml").write_text('[postgres]\nexisting = true\nhost = "db.example.com"\n')

    with _host(tmp_path) as (_, install_sizing_unit):
        run(root)

    install_sizing_unit.assert_not_called()


def test_an_unprovisioned_server_is_left_alone(tmp_path: Path) -> None:
    root = tmp_path / "benches"
    _bench(root, "one", "postgres")

    with _host(tmp_path, is_provisioned=False) as (_, install_sizing_unit):
        run(root)

    install_sizing_unit.assert_not_called()


def test_macos_is_left_alone(tmp_path: Path) -> None:
    root = tmp_path / "benches"
    _bench(root, "one", "postgres")

    with _host(tmp_path, is_linux=False) as (_, install_sizing_unit):
        run(root)

    install_sizing_unit.assert_not_called()


def test_a_failed_sizing_unit_is_retried_on_the_next_run(tmp_path: Path) -> None:
    root = tmp_path / "benches"
    _bench(root, "one", "postgres")

    with _host(tmp_path) as (config_dir, install_sizing_unit):
        install_sizing_unit.side_effect = [DatabaseError("no valid Unit section"), None]
        with pytest.raises(DatabaseError):
            run(root)
        assert "include_if_exists" not in (config_dir / "postgresql.conf").read_text()
        run(root)

    assert install_sizing_unit.call_count == 2
    assert "include_if_exists" in (config_dir / "postgresql.conf").read_text()
