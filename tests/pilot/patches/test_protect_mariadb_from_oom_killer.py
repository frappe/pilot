from __future__ import annotations

from pathlib import Path

from pilot.managers.processes.systemd import SystemdProcessManager
from pilot.patches.protect_mariadb_from_oom_killer import run

_TOML = """[bench]
name = "{name}"
python = "3.14"

[production]
enabled = {production}
process_manager = "systemd"

[admin]
domain = "admin-{name}.example.com"
"""


def _bench(root: Path, name: str, production: bool) -> None:
    (root / name).mkdir(parents=True)
    (root / name / "bench.toml").write_text(_TOML.format(name=name, production=str(production).lower()))


def test_production_benches_rewrite_their_units_once(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(SystemdProcessManager, "is_configured", lambda self: True)
    monkeypatch.setattr(
        SystemdProcessManager, "write_config", lambda self: calls.append(f"units:{self.bench.config.name}")
    )
    monkeypatch.setattr(
        SystemdProcessManager,
        "reload_manager_config",
        lambda self: calls.append(f"reload:{self.bench.config.name}"),
    )
    root = tmp_path / "benches"
    _bench(root, "one", production=True)
    _bench(root, "two", production=False)

    run(root)
    run(root)

    assert calls == ["units:one", "reload:one"]
