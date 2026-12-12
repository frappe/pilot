from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from pilot.patches.run_monitor_as_service import run

LEGACY_UNITS = {
    "pilot-monitor.timer": "monitor",
    "pilot-uptime.timer": "uptime",
    "pilot-uptime.service": "uptime",
}


def _bench(root: Path, name: str) -> None:
    (root / name).mkdir(parents=True)
    (root / name / "bench.toml").write_text(f'[bench]\nname = "{name}"\npython = "3.14"\n')


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A host on the timers. systemctl only records what it is asked."""
    state = SimpleNamespace(unit_dir=tmp_path / "user_units", root=tmp_path / "benches", commands=[])
    state.unit_dir.mkdir()
    for name, folder in LEGACY_UNITS.items():
        (tmp_path / "system" / folder).mkdir(parents=True, exist_ok=True)
        (tmp_path / "system" / folder / name).write_text("")
        (state.unit_dir / name).symlink_to(tmp_path / "system" / folder / name)
    monkeypatch.setattr("pilot.core.server.Server.root", tmp_path)
    monkeypatch.setattr("pilot.managers.systemd_user.user_unit_dir", lambda: state.unit_dir)
    monkeypatch.setattr(
        "subprocess.run",
        lambda argv, **kwargs: state.commands.append(argv[2:]) or SimpleNamespace(returncode=0),
    )
    _bench(state.root, "one")
    _bench(state.root, "two")
    return state


def test_the_timers_are_removed_once(host: SimpleNamespace) -> None:
    run(host.root)
    first, host.commands = host.commands, []
    run(host.root)

    assert first == [
        ["disable", "--now", *LEGACY_UNITS],
        ["daemon-reload"],
        ["reset-failed", *LEGACY_UNITS],
    ]
    assert host.commands == []
    assert list(host.unit_dir.iterdir()) == []
    assert list(host.unit_dir.parent.glob("system/*/*")) == []


def test_a_host_without_the_timers_is_only_marked_applied(host: SimpleNamespace) -> None:
    for name in LEGACY_UNITS:
        (host.unit_dir / name).unlink()
        next(host.unit_dir.parent.glob(f"system/*/{name}")).unlink()

    run(host.root)

    assert host.commands == []
