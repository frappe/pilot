from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from unittest.mock import PropertyMock, patch

import pytest

from pilot.config import PostgresConfig
from pilot.core.postgres_memory import calculate_postgres_memory
from pilot.managers.database import MariaDBManager, PostgresManager


@pytest.mark.parametrize(
    ("total_mb", "shared_buffers_mb", "max_connections"),
    [(2048, 512, 100), (4096, 1024, 100), (8192, 2048, 200), (16384, 4096, 300), (65536, 8192, 300)],
)
def test_postgres_takes_half_the_host_and_half_of_that_for_shared_buffers(
    total_mb: int, shared_buffers_mb: int, max_connections: int
) -> None:
    sizing = calculate_postgres_memory(total_mb)

    assert sizing.shared_buffers_mb == shared_buffers_mb
    assert sizing.max_connections == max_connections
    assert sizing.effective_cache_size_mb == total_mb // 2


def test_a_tiny_host_keeps_the_postgres_floor() -> None:
    sizing = calculate_postgres_memory(200)

    assert (sizing.shared_buffers_mb, sizing.max_connections) == (128, 100)


def test_a_smaller_share_shrinks_postgres() -> None:
    sizing = calculate_postgres_memory(8192, memory_share=0.25)

    assert (sizing.shared_buffers_mb, sizing.effective_cache_size_mb) == (1024, 2048)


@contextmanager
def _config_dir(tmp_path: Path, memory_share: float = 0.5):
    with (
        patch.object(PostgresManager, "config_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(PostgresManager, "_total_memory_mb", return_value=8192),
        patch.object(PostgresManager, "memory_share", new_callable=PropertyMock, return_value=memory_share),
    ):
        yield PostgresManager(PostgresConfig())


def test_sizing_is_included_once_and_last(tmp_path: Path) -> None:
    (tmp_path / "postgresql.conf").write_text("shared_buffers = 128MB\nhba_file = 'x'\n")
    with _config_dir(tmp_path) as manager:
        manager.write_memory_sizing()
        manager.include_memory_sizing()
        manager.include_memory_sizing()

    lines = (tmp_path / "postgresql.conf").read_text().splitlines()
    assert lines[-1] == f"include_if_exists '{tmp_path / 'pilot-memory.conf'}'"
    assert lines.count(lines[-1]) == 1
    assert "shared_buffers = 2048MB\n" in (tmp_path / "pilot-memory.conf").read_text()


@pytest.mark.parametrize(
    ("text", "is_custom"),
    [
        ("max_connections = 100\t\t# (change requires restart)\nshared_buffers = 128MB\n", False),
        ("#max_connections = 500\nmax_connections = 100\n", False),
        ("max_connections = 100\nmax_connections = 500\n", True),
        ("shared_buffers = '1GB'\n", True),
        ("shared_buffers 4GB\n", True),
        ("SHARED_BUFFERS = 4GB\n", True),
        ("effective_cache_size = 8GB\n", True),
        ("#include_dir = 'conf.d'\nmax_connections = 100\n", False),
        ("include_dir 'conf.d'\n", True),
    ],
)
def test_initdb_values_are_not_custom(tmp_path: Path, text: str, is_custom: bool) -> None:
    (tmp_path / "postgresql.conf").write_text(text)
    with _config_dir(tmp_path) as manager:
        assert manager.has_custom_memory_settings is is_custom


def _mariadb(tmp_path: Path, is_provisioned: bool):
    (tmp_path / "common_config.toml").write_text("[mariadb]\nmemory_share = 0.6\n")
    return (
        patch("pilot.core.server.Server.benches_dir", new_callable=PropertyMock, return_value=tmp_path),
        patch.object(MariaDBManager, "is_provisioned", return_value=is_provisioned),
    )


@pytest.mark.parametrize(("is_provisioned", "share"), [(False, 0.5), (True, 0.2)])
def test_postgres_takes_half_of_what_pilots_mariadb_leaves(
    tmp_path: Path, is_provisioned: bool, share: float
) -> None:
    benches, mariadb = _mariadb(tmp_path, is_provisioned)
    with benches, mariadb:
        assert PostgresManager(PostgresConfig()).memory_share == pytest.approx(share)
