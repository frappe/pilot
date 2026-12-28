from __future__ import annotations

from pathlib import Path

import pytest

from pilot.config.common import CommonConfig
from pilot.config.vpn import VpnConfig, VpnNetwork
from pilot.exceptions import ConfigError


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


def test_vpn_survives_a_write_and_a_key_from_a_newer_pilot(tmp_path: Path) -> None:
    vpn = VpnConfig(networks=[VpnNetwork("Office", "198.51.100.7/32")])
    CommonConfig(vpn=vpn).write(tmp_path)
    path = tmp_path / "common_config.toml"
    path.write_text(path.read_text().replace("[[vpn.networks]]", '[[vpn.networks]]\nmtu = "1280"'))

    assert "mtu" in path.read_text()
    assert CommonConfig.read(tmp_path).vpn == vpn
