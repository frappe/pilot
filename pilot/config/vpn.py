from __future__ import annotations

import ipaddress
from collections.abc import Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path

from pilot.config.schema import field_names
from pilot.exceptions import ConfigError
from pilot.internal.atomic_file import exclusive_file_lock


def parse_network(value: str) -> str:
    """The network in its normal form. Raises for a network that holds every address or this host."""
    try:
        if "%" in value:
            raise ValueError("Python accepts any text after a %, as the interface of an IPv6 address.")
        network = ipaddress.ip_network(value.strip(), strict=False)
    except ValueError as error:
        raise ConfigError(f"'{value}' is not an IP address or a network such as 10.8.0.0/24.") from error
    if network.prefixlen == 0:
        raise ConfigError(f"{network} holds every address, so it cannot be a VPN network.")
    if network.is_loopback:
        raise ConfigError(f"{network} is this server itself, so it cannot be a VPN network.")
    return str(network)


@dataclass
class VpnNetwork:
    """A network whose devices count as on the VPN, such as the fixed address of an office."""

    name: str
    address: str


@dataclass
class VpnConfig:
    """The VPN of this server, shared by every bench."""

    networks: list[VpnNetwork] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict) -> VpnConfig:
        """The VPN config from its TOML table."""
        return cls(
            networks=[
                VpnNetwork(**_known_fields(VpnNetwork, network)) for network in data.get("networks", [])
            ]
        )

    @property
    def is_enabled(self) -> bool:
        """Whether a device can be on the VPN."""
        return bool(self.networks)

    @property
    def addresses(self) -> list[str]:
        """The addresses of the networks."""
        return [network.address for network in self.networks]

    def add_network(self, name: str, address: str, proxy_servers: Iterable[str] = ()) -> None:
        """Add a network, unless it holds a proxy that forwards the traffic of every visitor."""
        name, address = name.strip(), parse_network(address)
        if not name or len(name) > 64:
            raise ConfigError("Enter a name of at most 64 characters.")
        if any(network.address == address for network in self.networks):
            raise ConfigError(f"{address} is already in the list.")
        if any(_overlaps(address, server) for server in proxy_servers):
            raise ConfigError(f"{address} holds a proxy server, so every visitor would be on the VPN.")
        self.networks.append(VpnNetwork(name=name, address=address))


def vpn_change_lock(benches_dir: Path) -> AbstractContextManager[None]:
    """Held while the VPN or something that needs it changes. Without it, a VPN could go while a site closes,
    or a rollback could undo the change of another person."""
    return exclusive_file_lock(benches_dir / "vpn")


def _known_fields(dataclass_type: type, table: dict) -> dict:
    """The keys of the table that this version of Pilot knows."""
    return {key: value for key, value in table.items() if key in field_names(dataclass_type)}


def _overlaps(left: str, right: str) -> bool:
    """Whether two networks share an address."""
    first, second = (ipaddress.ip_network(value, strict=False) for value in (left, right))
    return first.version == second.version and first.overlaps(second)
