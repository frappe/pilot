from __future__ import annotations

import base64
import binascii
import ipaddress
import re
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
class WireGuardTunnel:
    """The WireGuard VPN that this server joins as a client."""

    name: str
    address: str
    private_key: str
    public_key: str
    endpoint: str
    allowed_networks: list[str]
    preshared_key: str = ""
    # The ports of this server that a VPN device can reach.
    ports: list[int] = field(default_factory=lambda: [22, 80, 443])

    @classmethod
    def from_file(cls, name: str, text: str) -> WireGuardTunnel:
        """Read a WireGuard client file, as WireGuard servers export it. Keys that change the host,
        such as DNS and PostUp, do nothing here."""
        interface, peers = cls._parse_sections(text)
        if len(peers) != 1:
            raise ConfigError("The WireGuard file must have one [Peer] section.")
        addresses = _split(interface.get("address", ""))
        tunnel = cls(
            name=name.strip(),
            address=addresses[0].split("/")[0] if addresses else "",
            private_key=interface.get("privatekey", ""),
            public_key=peers[0].get("publickey", ""),
            preshared_key=peers[0].get("presharedkey", ""),
            endpoint=peers[0].get("endpoint", ""),
            allowed_networks=_split(peers[0].get("allowedips", "")),
        )
        tunnel.validate()
        return tunnel

    @staticmethod
    def _parse_sections(text: str) -> tuple[dict[str, str], list[dict[str, str]]]:
        """The [Interface] keys and the keys of each [Peer]. A key that repeats adds to its list."""
        interface: dict[str, str] = {}
        peers: list[dict[str, str]] = []
        section: dict[str, str] | None = None
        for raw_line in text.splitlines():
            line = raw_line.split("#", 1)[0].strip()
            if not line:
                continue
            if line.lower() == "[interface]":
                section = interface
            elif line.lower() == "[peer]":
                section = {}
                peers.append(section)
            else:
                key, separator, value = line.partition("=")
                if section is None or not separator:
                    raise ConfigError("This is not a WireGuard file.")
                key = key.strip().lower()
                section[key] = f"{section[key]},{value.strip()}" if key in section else value.strip()
        return interface, peers

    def validate(self) -> None:
        """Raise when the tunnel is invalid; normalize its networks."""
        if not self.name or len(self.name) > 64:
            raise ConfigError("Enter a name of at most 64 characters.")
        try:
            ipaddress.ip_address(self.address)
        except ValueError as error:
            raise ConfigError("The WireGuard file has no valid Address.") from error
        for label, key in (("PrivateKey", self.private_key), ("PublicKey", self.public_key)):
            _validate_key(label, key)
        if self.preshared_key:
            _validate_key("PresharedKey", self.preshared_key)
        self._validate_endpoint()
        if not self.allowed_networks:
            raise ConfigError("The WireGuard file has no AllowedIPs.")
        if any(network.strip().endswith("/0") for network in self.allowed_networks):
            raise ConfigError(
                "AllowedIPs in this file sends all traffic through the VPN. "
                "Set it to the network of your VPN devices, such as 10.8.0.0/24."
            )
        self.allowed_networks = [parse_network(network) for network in self.allowed_networks]

    def set_ports(self, ports: object) -> None:
        """Open only these ports to the VPN. Raises when the list has no port or something else in it."""
        if not isinstance(ports, list) or not ports:
            raise ConfigError("Enter at least one port, such as 443.")
        for port in ports:
            if type(port) is not int or not 0 < port < 65536:
                raise ConfigError(f"'{port}' is not a port. Use numbers from 1 to 65535.")
        self.ports = list(dict.fromkeys(ports))

    def _validate_endpoint(self) -> None:
        """Raise when the endpoint is not a host and a port."""
        host, separator, port = self.endpoint.rpartition(":")
        is_host = re.fullmatch(r"[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\]", host)
        if not separator or not is_host or not port.isdigit() or not 0 < int(port) < 65536:
            raise ConfigError("The WireGuard file has no valid Endpoint, such as vpn.example.com:51820.")


@dataclass
class VpnConfig:
    """The VPN of this server, shared by every bench."""

    networks: list[VpnNetwork] = field(default_factory=list)
    wireguard: WireGuardTunnel | None = None

    @classmethod
    def from_dict(cls, data: dict) -> VpnConfig:
        """The VPN config from its TOML table."""
        tunnel = data.get("wireguard")
        return cls(
            networks=[
                VpnNetwork(**_known_fields(VpnNetwork, network)) for network in data.get("networks", [])
            ],
            wireguard=WireGuardTunnel(**_known_fields(WireGuardTunnel, tunnel)) if tunnel else None,
        )

    @property
    def is_enabled(self) -> bool:
        """Whether a device can be on the VPN."""
        return bool(self.networks or self.wireguard)

    @property
    def addresses(self) -> list[str]:
        """The networks that reach nginx on its public ports. The WireGuard network is not one of them:
        its devices arrive on the tunnel's own ports, and the same range can belong to other hosts on
        the network of this server."""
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


def _split(value: str) -> list[str]:
    """The entries of a comma-separated value."""
    return [entry.strip() for entry in value.split(",") if entry.strip()]


def _overlaps(left: str, right: str) -> bool:
    """Whether two networks share an address."""
    first, second = (ipaddress.ip_network(value, strict=False) for value in (left, right))
    return first.version == second.version and first.overlaps(second)


def _validate_key(label: str, key: str) -> None:
    """Raise when a WireGuard key is not 32 bytes in base64."""
    try:
        is_valid = len(base64.b64decode(key, validate=True)) == 32
    except (binascii.Error, ValueError):
        is_valid = False
    if not is_valid:
        raise ConfigError(f"The WireGuard file has no valid {label}.")
