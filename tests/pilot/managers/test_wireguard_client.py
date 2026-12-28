from __future__ import annotations

import json
from pathlib import Path

import pytest

from pilot.config.vpn import WireGuardTunnel
from pilot.managers import wireguard
from pilot.managers.wireguard import WireGuardClient

TUNNEL = WireGuardTunnel("Home", "10.8.0.12", "private", "public", "vpn.test:51820", ["10.8.0.0/24"], ports=[22, 443])


@pytest.fixture
def commands(tmp_path: Path, monkeypatch) -> list[str]:
    """The systemctl actions that the client ran, on a host that only this test sees."""
    actions: list[str] = []
    monkeypatch.setattr(WireGuardClient, "user_unit_dir", tmp_path / "units")
    monkeypatch.setattr(wireguard, "run_command", lambda argv, **kwargs: actions.append(argv[2]))
    return actions


def test_client_restarts_only_for_a_change(tmp_path: Path, commands: list[str]) -> None:
    client = WireGuardClient(tmp_path)

    client.start(TUNNEL)
    assert commands == ["daemon-reload", "enable", "restart"]

    commands.clear()
    client.start(TUNNEL)
    assert commands == ["start"]


def test_client_file_has_the_keys_that_the_program_reads(tmp_path: Path, commands: list[str]) -> None:
    WireGuardClient(tmp_path).start(TUNNEL)

    config = tmp_path / "system" / "vpn" / "client.json"
    assert json.loads(config.read_text()) == {
        "address": "10.8.0.12",
        "private_key": "private",
        "public_key": "public",
        "preshared_key": "",
        "endpoint": "vpn.test:51820",
        "allowed_networks": ["10.8.0.0/24"],
        "forwards": {
            "22": {"target": "127.0.0.1:22", "sends_device_address": False},
            "443": {"target": "127.0.0.1:17443", "sends_device_address": True},
        },
    }
    assert config.stat().st_mode & 0o777 == 0o600


def test_stopped_client_leaves_no_keys(tmp_path: Path, commands: list[str]) -> None:
    client = WireGuardClient(tmp_path)
    client.start(TUNNEL)
    commands.clear()

    client.stop()

    assert commands == ["disable", "daemon-reload"]
    assert not [path for path in tmp_path.rglob("*") if path.is_file() and "private" in path.read_text()]
