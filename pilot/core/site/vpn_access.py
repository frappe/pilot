from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import unquote

from pilot.config.common import CommonConfig
from pilot.config.site_access import SITE_ACCESS_KEY, SiteAccess
from pilot.config.vpn import vpn_change_lock
from pilot.exceptions import BenchError, CommandError, ConfigError

if TYPE_CHECKING:
    from pilot.core.site import Site


class SiteVpnAccess:
    """Which requests to a site need the VPN. Reach it as `site.vpn_access`."""

    def __init__(self, site: Site) -> None:
        self.site = site

    @property
    def rules(self) -> SiteAccess:
        """The saved rules."""
        return SiteAccess.from_site_config(self.site.config_file.read())

    def save(self, access: SiteAccess) -> None:
        """Save the rules and give them to nginx. When nginx refuses them, the old rules stay."""
        with vpn_change_lock(self.site.bench.path.parent):
            self._save_locked(access)

    def _save_locked(self, access: SiteAccess) -> None:
        """Save the rules, while no other VPN change runs."""
        from pilot.managers.nginx import NginxManager

        bench = self.site.bench
        if access.is_restricted:
            self.check_vpn(bench)
        self.load_request_guard(access)
        previous = self._store({SITE_ACCESS_KEY: access.to_dict()} if access != SiteAccess() else {})
        if not bench.config.production.enabled:
            return
        try:
            NginxManager(bench).apply_config()
        except Exception as error:
            self._store(previous)
            if isinstance(error, CommandError):
                raise ConfigError(
                    f"nginx did not accept these rules, so the old ones stay. {error}"
                ) from error
            raise

    def load_request_guard(self, access: SiteAccess) -> None:
        """Make the web process check `cmd`, when these rules leave a path that a visitor can open."""
        bench = self.site.bench
        if bench.config.production.enabled and access.is_restricted and access.has_public_paths:
            bench.request_guard.ensure_loaded()

    @staticmethod
    def check_vpn(bench) -> None:
        """Raise when a page that needs the VPN could not work: no VPN, or no nginx to check it."""
        if not bench.config.production.enabled:
            raise BenchError("VPN access needs a production bench.")
        if not CommonConfig.read(bench.path.parent).vpn.is_enabled:
            raise BenchError("Add a VPN in the settings of Pilot first.")

    @staticmethod
    def test(access: SiteAccess, method: str, path: str) -> dict:
        """Who can open a request under these rules, and the index of the rule that decides it."""
        return access.decide(method, unquote(path.split("?", 1)[0]))

    def _store(self, values: dict) -> dict:
        """Replace the saved rules, or remove them. Returns what was saved."""
        with self.site.config_file.updating() as config:
            previous = {key: config[key] for key in (SITE_ACCESS_KEY,) if key in config}
            config.pop(SITE_ACCESS_KEY, None)
            config.update(values)
        return previous
