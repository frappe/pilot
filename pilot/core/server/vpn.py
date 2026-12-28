from __future__ import annotations

import copy
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from pilot.config.common import CommonConfig
from pilot.config.proxy import CLOUDFLARE_NETWORKS
from pilot.config.vpn import VpnConfig, WireGuardTunnel, vpn_change_lock
from pilot.exceptions import ConfigError, VpnInUseError
from pilot.managers.wireguard import WireGuardClient

if TYPE_CHECKING:
    from pilot.core.bench import Bench
    from pilot.core.server import Server


class ServerVpn:
    """The VPN that every bench of the host shares. Reach it as `Server().vpn`."""

    def __init__(self, server: Server) -> None:
        self.server = server

    @property
    def config(self) -> VpnConfig:
        """The saved VPN config."""
        return CommonConfig.read(self.server.benches_dir).vpn

    @property
    def client(self) -> WireGuardClient:
        """The WireGuard client of the host."""
        return WireGuardClient(self.server.root)

    @property
    def users(self) -> list[str]:
        """The sites and Pilots that need the VPN, as names for a person."""
        names = []
        for bench in self._benches:
            if bench.config.admin.is_vpn_only:
                names.append(f"Pilot ({bench.config.name})")
            names += [site.config.name for site in bench.sites() if site.config.access.is_restricted]
        return names

    @property
    def tunnel_names(self) -> list[str]:
        """The names that a browser can open through the WireGuard tunnel: those with a certificate on this
        host. A name whose HTTPS ends at an edge proxy has none, and the tunnel does not pass the edge."""
        from pilot.managers.nginx import NginxManager

        names = []
        for bench in self._benches:
            if not bench.config.production.enabled:
                continue
            nginx = NginxManager(bench)
            if bench.config.admin.tls and nginx.has_admin_cert:
                names.append(bench.config.admin.domain)
            for site in bench.sites():
                names += nginx.serviceable_tls_domains(site.config, ssl_ready=True)
        return names

    def add_network(self, name: str, address: str) -> None:
        """Count the devices of a network as on the VPN."""
        from pilot.core.adapters.domain_provider import DomainRouteProvider

        proxy_servers = [*DomainRouteProvider.proxy_servers(), *CLOUDFLARE_NETWORKS]
        with self._changing() as vpn:
            vpn.add_network(name, address, proxy_servers)

    def remove_network(self, address: str) -> None:
        """Forget a network."""
        with self._changing() as vpn:
            if not any(network.address == address for network in vpn.networks):
                raise ConfigError(f"{address} is not in the list.")
            vpn.networks = [network for network in vpn.networks if network.address != address]

    def connect(self, name: str, file_text: str) -> None:
        """Join a WireGuard VPN with the client file that its server made for this host. It replaces the
        WireGuard VPN that the host is on."""
        tunnel = WireGuardTunnel.from_file(name, file_text)
        self.client.check_support()
        with self._changing() as vpn:
            if vpn.wireguard:
                tunnel.ports = vpn.wireguard.ports
            vpn.wireguard = tunnel

    def set_ports(self, ports: object) -> None:
        """Open only these ports of the host to the devices of the WireGuard VPN."""
        with self._changing() as vpn:
            if not vpn.wireguard:
                raise ConfigError("Connect a WireGuard VPN first.")
            vpn.wireguard.set_ports(ports)

    def disconnect(self) -> None:
        """Leave the WireGuard VPN."""
        with self._changing() as vpn:
            vpn.wireguard = None

    @contextmanager
    def _changing(self) -> Iterator[VpnConfig]:
        """Save a change and publish it. When the publish fails, the old VPN comes back."""
        with vpn_change_lock(self.server.benches_dir):
            yield from self._change_locked()

    def _change_locked(self) -> Iterator[VpnConfig]:
        """The change, while no other VPN change runs."""
        with CommonConfig.open(self.server.benches_dir) as config:
            previous = copy.deepcopy(config.vpn)
            yield config.vpn
            if not config.vpn.is_enabled and (users := self.users):
                raise VpnInUseError(users)
            self._refuse_own_ports(config.vpn)
            changed = copy.deepcopy(config.vpn)
        try:
            self._publish(changed)
        except Exception:
            with CommonConfig.open(self.server.benches_dir) as config:
                config.vpn = previous
            try:
                self._publish(previous)
            except Exception:
                logging.exception("Could not put the previous VPN back.")
            raise

    def _refuse_own_ports(self, vpn: VpnConfig) -> None:
        """Raise when the VPN would reach a process of Pilot without nginx. Redis has no password, and the
        web process trusts the headers that it gets."""
        from pilot.core.bench.creator import BenchCreator
        from pilot.managers.nginx import TUNNEL_LISTEN

        own = {int(address.rpartition(":")[2]) for address in (TUNNEL_LISTEN.http, TUNNEL_LISTEN.https)}
        for bench in self._benches:
            own |= BenchCreator.get_configured_ports(bench.config)
        if vpn.wireguard and (ports := sorted(own.intersection(vpn.wireguard.ports))):
            raise ConfigError(f"Pilot uses port {ports[0]} itself, so the VPN cannot open it.")

    def _publish(self, vpn: VpnConfig) -> None:
        """Give the VPN to nginx on every production bench, and to the WireGuard client."""
        from pilot.managers.nginx import NginxManager

        for bench in self._benches:
            if bench.config.production.enabled:
                NginxManager(bench).apply_config()
        if vpn.wireguard:
            self.client.start(vpn.wireguard)
        else:
            self.client.stop()

    @property
    def _benches(self) -> list[Bench]:
        """Every bench of the host."""
        return [self.server.bench(path) for path in self.server.bench_paths]
