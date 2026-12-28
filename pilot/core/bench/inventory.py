from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.exceptions import BenchError
from pilot.internal.validators import is_server_name

if TYPE_CHECKING:
    from pilot.config import AppConfig
    from pilot.core.app import App
    from pilot.core.bench import Bench
    from pilot.core.site import Site


class BenchInventory:
    def __init__(self, bench: "Bench") -> None:
        self.bench = bench

    def app(self, name: str) -> "App":
        """The app with this name; try the dashed directory name too."""
        app_path = self.bench.apps_path / name
        if not app_path.is_dir():
            app_path = self.bench.apps_path / name.replace("_", "-")

        if not app_path.is_dir():
            raise BenchError(f"App {name} not found in bench")

        return self.get_app_at(app_path)

    def apps(self) -> list["App"]:
        """Every app directory under apps, sorted by name."""
        if not self.bench.apps_path.is_dir():
            return []
        return [
            self.get_app_at(app_path)
            for app_path in sorted(self.bench.apps_path.iterdir())
            if app_path.is_dir() and (app_path / ".git").exists()
        ]

    def get_app_at(self, app_path: Path) -> "App":
        """The app at `app_path`, with git state over bench.toml for its branch. bench.toml
        supplies the path of a linked checkout."""
        from pilot.config import AppConfig
        from pilot.core.app import App

        configured = self.get_configured_app(app_path.name)
        return App(
            AppConfig(
                name=app_path.name,
                repo=self._git_remote(app_path),
                branch=self._git_branch(app_path) or configured.branch,
                path=configured.path,
                follow_branch=configured.follow_branch,
            ),
            self.bench,
        )

    def registered_apps(self) -> list[str]:
        """The app names in sites/apps.txt."""
        apps_txt = self.bench.sites_path / "apps.txt"
        return apps_txt.read_text().splitlines() if apps_txt.exists() else []

    def is_app_installed(self, name: str) -> bool:
        """Whether the app's module is installed in the bench environment."""
        from pilot.config import AppConfig
        from pilot.core.app import App

        module_name = App(AppConfig(name=name, repo="", branch=""), self.bench).module_name
        return module_name in self.registered_apps()

    def init_apps(self) -> list["App"]:
        """The apps listed in bench.toml."""
        from pilot.core.app import App

        return [App(app_config, self.bench) for app_config in self.bench.config.apps]

    def sites(self) -> list["Site"]:
        """Every site directory with a site_config.json and a name nginx can serve."""
        from pilot.core.site import Site

        if not self.bench.sites_path.is_dir():
            return []
        result = []
        for site_dir in sorted(self.bench.sites_path.iterdir()):
            config_path = site_dir / "site_config.json"
            # A symlink here is the compatibility path a rename leaves behind while
            # it swings over; counting it would render the same site twice.
            if site_dir.is_symlink():
                continue
            if site_dir.is_dir() and config_path.exists():
                if not is_server_name(site_dir.name):
                    logging.warning("Ignored the site folder %r: its name is not a hostname.", site_dir.name)
                    continue
                raw = self._read_site_config(config_path)
                result.append(Site(self._site_config(site_dir.name, raw), self.bench))
        return result

    def write_apps_txt(self) -> None:
        """Write sites/apps.txt from the app directories."""
        apps_txt = self.bench.sites_path / "apps.txt"
        names = [app.config.name for app in self.apps()]
        apps_txt.write_text("\n".join(names) + "\n" if names else "")

    def _site_config(self, name: str, raw: dict):
        """The site config built from a raw site_config.json, without the domains nginx cannot serve."""
        from pilot.config import RoutePolicy, SiteConfig, SiteDomain
        from pilot.config.site_access import SiteAccess

        domains = [SiteDomain.from_entry(entry) for entry in (raw.get("domains") or [])]
        domains = [domain for domain in domains if is_server_name(domain.name)]
        primary = str(raw.get("host_name") or "").strip().split("://", 1)[-1]
        return SiteConfig(
            name=name,
            apps=[],
            ssl=bool(raw.get("ssl")),
            domains=domains,
            primary_domain=primary if is_server_name(primary) else "",
            cert_name=str(raw.get("cert_name") or ""),
            route=RoutePolicy.from_dict(raw["route"]) if raw.get("route") else None,
            access=SiteAccess.from_site_config(raw),
        )

    def _read_site_config(self, path: Path) -> dict:
        """The parsed site config. One that cannot be read has no known VPN rules, so its site is closed."""
        try:
            return json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return {"vpn_access": None}

    @staticmethod
    def _git_remote(path: Path) -> str:
        """The remote URL of the repository."""
        from pilot.internal.git import GitRepo

        return GitRepo(path).remote_url

    @staticmethod
    def _git_branch(path: Path) -> str:
        """The current branch of the repository."""
        from pilot.internal.git import GitRepo

        return GitRepo(path).branch

    def get_configured_app(self, name: str) -> "AppConfig":
        """The bench.toml entry for this app, or an empty one when it has none. Its branch
        covers a pinned checkout that leaves HEAD detached."""
        from pilot.config import AppConfig

        return next(
            (app for app in self.bench.config.apps if app.name == name),
            AppConfig(name=name, repo="", branch=""),
        )
