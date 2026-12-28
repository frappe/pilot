from __future__ import annotations

from pathlib import Path

from pilot.config.common import CommonConfig
from pilot.config.vpn import VpnNetwork
from pilot.internal.patch_runner import patch_names
from pilot.patches.remove_wireguard_client import run

CONFIG = """
[[vpn.networks]]
name = "Office"
address = "198.51.100.7/32"

[vpn.wireguard]
name = "Home"
address = "10.8.0.12"
private_key = "SecretKey"
public_key = "public"
endpoint = "vpn.test:51820"
allowed_networks = ["10.8.0.0/24", "10.9.0.0/16"]
preshared_key = "shared"
ports = [22, 443]
"""


def test_tunnel_becomes_a_wg_quick_file(tmp_path: Path, capsys) -> None:
    benches = tmp_path / "benches"
    benches.mkdir()
    config = benches / "common_config.toml"
    config.write_text(CONFIG)

    run(benches)
    first = capsys.readouterr().out
    run(benches)

    file = tmp_path / "system" / "vpn" / "wireguard.conf"
    assert file.read_text().splitlines() == [
        "[Interface]",
        "PrivateKey = SecretKey",
        "Address = 10.8.0.12",
        "",
        "[Peer]",
        "PublicKey = public",
        "Endpoint = vpn.test:51820",
        "AllowedIPs = 10.8.0.0/24, 10.9.0.0/16",
        "PersistentKeepalive = 25",
        "PresharedKey = shared",
    ]
    assert file.stat().st_mode & 0o777 == 0o600
    assert "SecretKey" not in config.read_text()
    assert CommonConfig.read(benches).vpn.networks == [VpnNetwork("Office", "198.51.100.7/32")]
    assert str(file) in first and "10.8.0.0/24, 10.9.0.0/16" in first and "SecretKey" not in first
    assert capsys.readouterr().out == ""


def test_patch_runs_before_another_patch_can_drop_the_keys() -> None:
    assert patch_names("post_update")[0] == "remove_wireguard_client"
