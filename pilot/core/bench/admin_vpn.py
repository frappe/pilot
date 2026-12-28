from __future__ import annotations

from typing import TYPE_CHECKING

from pilot.config import BenchConfig
from pilot.config.vpn import vpn_change_lock
from pilot.core.site.vpn_access import SiteVpnAccess

if TYPE_CHECKING:
    from pilot.core.bench import Bench


class AdminVpnAccess:
    """Opens the Admin of a bench only on the VPN. Reach it as `bench.admin_vpn`."""

    def __init__(self, bench: Bench) -> None:
        self.bench = bench

    def set_vpn_only(self, is_vpn_only: bool) -> None:
        """Save the setting and give it to nginx. When nginx fails, the old setting stays."""
        with vpn_change_lock(self.bench.path.parent):
            self._set_locked(is_vpn_only)

    def _set_locked(self, is_vpn_only: bool) -> None:
        """Save the setting, while no other VPN change runs."""
        if is_vpn_only:
            SiteVpnAccess.check_vpn(self.bench)
        previous = self._store(is_vpn_only)
        try:
            self._apply()
        except Exception:
            self._store(previous)
            raise

    def _apply(self) -> None:
        """Give the setting to nginx."""
        from pilot.managers.nginx import NginxManager

        if self.bench.config.production.enabled:
            NginxManager(self.bench).apply_config()

    def _store(self, is_vpn_only: bool) -> bool:
        """Save the setting in bench.toml. Returns what was saved."""
        with BenchConfig.open(self.bench.path) as config:
            previous = config.admin.is_vpn_only
            config.admin.is_vpn_only = is_vpn_only
        self.bench.config.admin.is_vpn_only = is_vpn_only
        return previous
