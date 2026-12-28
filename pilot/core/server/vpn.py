from __future__ import annotations

import copy
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING

from pilot.config.common import CommonConfig
from pilot.config.proxy import CLOUDFLARE_NETWORKS
from pilot.config.vpn import VpnConfig, vpn_change_lock
from pilot.exceptions import ConfigError, VpnInUseError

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
    def users(self) -> list[str]:
        """The sites and Pilots that need the VPN, as names for a person."""
        names = []
        for bench in self._benches:
            if bench.config.admin.is_vpn_only:
                names.append(f"Pilot ({bench.config.name})")
            names += [site.config.name for site in bench.sites() if site.config.access.is_restricted]
        return names

    @property
    def client(self) -> SimpleNamespace:
        """Nothing. The updater of v1.0.0-rc.27 restarts its WireGuard client after it installs this version."""
        return SimpleNamespace(restart_with_new_program=lambda: None)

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
        try:
            self._publish()
        except Exception:
            with CommonConfig.open(self.server.benches_dir) as config:
                config.vpn = previous
            try:
                self._publish()
            except Exception:
                logging.exception("Could not put the previous VPN back.")
            raise

    def _publish(self) -> None:
        """Give the VPN to nginx on every production bench."""
        from pilot.managers.nginx import NginxManager

        for bench in self._benches:
            if bench.config.production.enabled:
                NginxManager(bench).apply_config()

    @property
    def _benches(self) -> list[Bench]:
        """Every bench of the host."""
        return [self.server.bench(path) for path in self.server.bench_paths]
