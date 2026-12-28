from __future__ import annotations

from pathlib import Path

import pytest

from pilot.config.common import CommonConfig
from pilot.config.vpn import VpnConfig, VpnNetwork, WireGuardTunnel
from pilot.exceptions import ConfigError

KEY = "A" * 43 + "="
WIREGUARD_FILE = f"""
[Interface]
PrivateKey = {KEY}
Address = 10.8.0.12/32, fd00::12/128
DNS = 10.8.0.1
PostUp = rm -rf /

[Peer]  # the hub
PublicKey = {"B" * 43}=
AllowedIPs = 10.8.0.0/24
AllowedIPs = 10.9.0.7/16
Endpoint = vpn.example.com:51820
"""


def test_wireguard_file_gives_the_tunnel() -> None:
    assert WireGuardTunnel.from_file(" Home ", WIREGUARD_FILE) == WireGuardTunnel(
        name="Home",
        address="10.8.0.12",
        private_key=KEY,
        public_key="B" * 43 + "=",
        endpoint="vpn.example.com:51820",
        allowed_networks=["10.8.0.0/24", "10.9.0.0/16"],
        ports=[22, 80, 443],
    )


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("AllowedIPs = 10.8.0.0/24", "AllowedIPs = 0.0.0.0/0", "all traffic"),
        ("AllowedIPs = 10.8.0.0/24", "AllowedIPs = 127.0.0.0/8", "this server itself"),
        ("10.8.0.12/32", "home", "no valid Address"),
        (f"PrivateKey = {KEY}", "PrivateKey = short", "no valid PrivateKey"),
        ("vpn.example.com:51820", "vpn.example.com", "no valid Endpoint"),
        ("vpn.example.com:51820", "vpn.example.com:70000", "no valid Endpoint"),
        ("[Peer]", "[Peer]\n[Peer]", "one .Peer. section"),
        ("[Interface]", "", "not a WireGuard file"),
    ],
)
def test_wireguard_file_that_cannot_work_is_refused(old: str, new: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        WireGuardTunnel.from_file("Home", WIREGUARD_FILE.replace(old, new, 1))


@pytest.mark.parametrize(
    ("address", "message"),
    [
        ("0.0.0.0/0", "every address"),
        ("fe80::1%a 1; }", "not an IP address"),
        ("::/0", "every address"),
        ("127.0.0.1", "this server itself"),
        ("203.0.113.0/24", "holds a proxy server"),
        ("198.51.100.7", "already in the list"),
        ("office", "not an IP address"),
    ],
)
def test_network_that_would_open_too_much_is_refused(address: str, message: str) -> None:
    vpn = VpnConfig(networks=[VpnNetwork("Office", "198.51.100.7/32")])

    with pytest.raises(ConfigError, match=message):
        vpn.add_network("New", address, proxy_servers=["203.0.113.9"])

    assert vpn.networks == [VpnNetwork("Office", "198.51.100.7/32")]


@pytest.mark.parametrize("ports", [[], None, "443", [0], [65536], ["443"], [True]])
def test_ports_that_are_not_ports_are_refused(ports: object) -> None:
    tunnel = WireGuardTunnel.from_file("Home", WIREGUARD_FILE)

    with pytest.raises(ConfigError, match="port"):
        tunnel.set_ports(ports)

    assert tunnel.ports == [22, 80, 443]


def test_vpn_survives_a_write_and_a_key_from_a_newer_pilot(tmp_path: Path) -> None:
    tunnel = WireGuardTunnel.from_file("Home", WIREGUARD_FILE)
    tunnel.set_ports([443, 3310])
    vpn = VpnConfig(networks=[VpnNetwork("Office", "198.51.100.7/32")], wireguard=tunnel)
    CommonConfig(vpn=vpn).write(tmp_path)
    path = tmp_path / "common_config.toml"
    path.write_text(path.read_text().replace("[vpn.wireguard]", '[vpn.wireguard]\nmtu = "1280"'))

    assert "mtu" in path.read_text()
    assert CommonConfig.read(tmp_path).vpn == vpn
