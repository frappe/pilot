from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from pilot.core.site.clone_database import SiteDatabaseClone
from pilot.core.site.clone_ephemeral import EphemeralSiteCloner
from pilot.exceptions import BenchError
from tests.pilot.commands.test_commands import make_bench


def _make_sqlite_site(bench, name: str = "test_site") -> Path:
    site_dir = bench.sites_path / name
    db_dir = site_dir / "db"
    db_dir.mkdir(parents=True)
    (site_dir / "public" / "files").mkdir(parents=True)
    (site_dir / "public" / "files" / "sample.txt").write_text("hello")
    db_name = "_src1234567890ab"
    db_path = db_dir / f"{db_name}.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE items (name TEXT)")
        conn.execute("INSERT INTO items VALUES ('alpha')")
        conn.commit()
    (site_dir / "site_config.json").write_text(
        json.dumps(
            {
                "db_type": "sqlite",
                "db_name": db_name,
                "encryption_key": "enc-key",
                "allow_tests": True,
                "pilot_auth_token": "secret-source-token",
                "host_name": "https://prod.example.com",
                "ssl": True,
            }
        )
    )
    return site_dir


def test_ephemeral_sqlite_clone_isolates_db_and_strips_source_identity(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    _make_sqlite_site(bench)

    clones = bench.site("test_site").clone_ephemeral(
        ["test_site_1", "test_site_2"], on_progress=lambda _msg: None
    )

    assert len(clones) == 2
    seen_db_names: set[str] = set()
    for clone in clones:
        cfg = json.loads((clone.path / "site_config.json").read_text())
        assert cfg["db_type"] == "sqlite"
        assert cfg["pause_scheduler"] == 1
        assert cfg["mute_emails"] == 1
        assert cfg["encryption_key"] == "enc-key"
        assert cfg["allow_tests"] is True
        assert not ({"pilot_auth_token", "host_name", "ssl"} & cfg.keys())
        seen_db_names.add(cfg["db_name"])
        db_file = clone.path / "db" / f"{cfg['db_name']}.db"
        with sqlite3.connect(db_file) as conn:
            assert conn.execute("SELECT name FROM items").fetchall() == [("alpha",)]
        assert (clone.path / "public" / "files" / "sample.txt").read_text() == "hello"
    assert len(seen_db_names) == 2


def test_ephemeral_sqlite_clone_tmpfs_symlink_and_collision_guard(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    _make_sqlite_site(bench)
    fake_shm = tmp_path / "fake-shm"

    clones = EphemeralSiteCloner(bench.site("test_site"), ["worker_1"], tmpfs=True, tmpfs_root=fake_shm).run(
        on_progress=lambda _msg: None
    )

    db_dir = clones[0].path / "db"
    assert db_dir.is_symlink()
    assert db_dir.resolve() == (fake_shm / "worker_1" / "db").resolve()
    cfg = json.loads((clones[0].path / "site_config.json").read_text())
    with sqlite3.connect(db_dir / f"{cfg['db_name']}.db") as conn:
        assert conn.execute("SELECT name FROM items").fetchall() == [("alpha",)]

    (fake_shm / "worker_2").mkdir(mode=0o700)
    with pytest.raises(BenchError, match="already exists"):
        EphemeralSiteCloner(bench.site("test_site"), ["worker_2"], tmpfs=True, tmpfs_root=fake_shm).run(
            on_progress=lambda _msg: None
        )
    assert not (bench.sites_path / "worker_2").exists()
    assert (fake_shm / "worker_2").exists()


def test_ephemeral_mariadb_clone_dumps_once_and_rolls_back_on_partial_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bench = make_bench(tmp_path)
    site_dir = bench.sites_path / "test_site"
    site_dir.mkdir(parents=True)
    (site_dir / "site_config.json").write_text(
        json.dumps(
            {
                "db_type": "mariadb",
                "db_name": "_src000000000001",
                "db_user": "_src000000000001",
                "db_password": "secret",
                "allow_tests": True,
            }
        )
    )

    with pytest.raises(BenchError, match="only supported for SQLite"):
        bench.site("test_site").clone_ephemeral(["shard_1"], tmpfs=True)

    dump_calls: list[Path] = []
    restored_dbs: list[str] = []
    cleaned_dbs: list[str] = []

    def fake_dump(cls, original, source_bench, output: Path) -> None:
        dump_calls.append(output)
        output.write_bytes(b"-- dump\n")

    def fake_restore(self: SiteDatabaseClone, dump_path: Path) -> None:
        assert dump_path.is_file()
        restored_dbs.append(self.config["db_name"])
        if self.destination.config.name == "shard_fail":
            raise BenchError("simulated import failure")

    monkeypatch.setattr(SiteDatabaseClone, "dump_mariadb_to_file", classmethod(fake_dump))
    monkeypatch.setattr(SiteDatabaseClone, "restore_mariadb_from_file", fake_restore)
    monkeypatch.setattr(SiteDatabaseClone, "cleanup", lambda self: cleaned_dbs.append(self.config["db_name"]))

    clones = bench.site("test_site").clone_ephemeral(["shard_1", "shard_2"], on_progress=lambda _msg: None)
    assert len(dump_calls) == 1
    assert len(clones) == 2
    assert len(set(restored_dbs)) == 2

    with pytest.raises(BenchError, match="simulated import failure"):
        bench.site("test_site").clone_ephemeral(["shard_ok", "shard_fail"], on_progress=lambda _msg: None)
    assert not (bench.sites_path / "shard_ok").exists()
    assert not (bench.sites_path / "shard_fail").exists()
    assert len(cleaned_dbs) == 2


def test_ephemeral_clone_rejects_escaping_upload_symlink_and_duplicates(tmp_path: Path) -> None:
    bench = make_bench(tmp_path)
    site_dir = _make_sqlite_site(bench)

    with pytest.raises(BenchError, match="Duplicate"):
        bench.site("test_site").clone_ephemeral(["dup.localhost", "dup.localhost"])

    outside = tmp_path / "secret.txt"
    outside.write_text("nope")
    (site_dir / "public" / "files" / "escape.txt").symlink_to(outside)
    with pytest.raises(BenchError, match="escapes its upload directory"):
        bench.site("test_site").clone_ephemeral(["worker_1"], on_progress=lambda _msg: None)
    assert not (bench.sites_path / "worker_1").exists()
