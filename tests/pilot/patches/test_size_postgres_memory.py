from __future__ import annotations

from pathlib import Path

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


def test_benches_on_pilots_postgres_size_it_once(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(HostPlatform, "is_linux", property(lambda self: True))
    monkeypatch.setattr(PostgresManager, "is_provisioned", lambda self: True)
    monkeypatch.setattr(PostgresManager, "write_memory_sizing", lambda self: calls.append("sized"))
    root = tmp_path / "benches"
    _bench(root, "one", "postgres")
    _bench(root, "two", "mariadb")

    run(root)
    run(root)

    assert calls == ["sized"]


def test_macos_is_left_alone(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(HostPlatform, "is_linux", property(lambda self: False))
    monkeypatch.setattr(PostgresManager, "write_memory_sizing", lambda self: calls.append("sized"))
    root = tmp_path / "benches"
    _bench(root, "one", "postgres")

    run(root)

    assert calls == []
