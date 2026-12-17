from __future__ import annotations

import json
import os
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TYPE_CHECKING

from pilot.config import SiteConfig
from pilot.config.site import email_sender_name
from pilot.core.site.creation import SiteCreationOwner
from pilot.exceptions import BenchError
from pilot.internal.tasks.process import TASK_ID_ENV

if TYPE_CHECKING:
    from pilot.config import RoutePolicy
    from pilot.core.bench import Bench
    from pilot.core.site import Site


MIN_OVERLAP_CPUS = 2
OVERLAP_SITE_RESERVE_MB = 1536


class SiteProvisioner:
    def __init__(
        self,
        bench: "Bench",
        name: str,
        apps: list[str],
        admin_password: str | None,
        db_type: str | None = None,
        skip_assets: bool = False,
    ) -> None:
        if skip_assets and bench.config.production.enabled:
            raise BenchError("Cannot skip assets on a production bench.")
        self.bench = bench
        self.name = name
        self.apps = apps
        self.admin_password = admin_password
        self.db_type = db_type
        self.skip_assets = skip_assets

    def provision(self, on_progress: Callable[[str], None], *, schedule_backups: bool = True) -> "Site":
        """Create the site under its creation lock and return it."""
        with SiteCreationOwner(self.bench.path, self.name).locked() as owner:
            via_wildcard = validate_new_site(self.bench, self.name, self.apps)
            self.bench.site_aliases.release(self.name)
            owner.claim(os.environ.get(TASK_ID_ENV, ""))
            return self._provision(via_wildcard, on_progress, schedule_backups)

    def _provision(
        self, via_wildcard: bool, on_progress: Callable[[str], None], schedule_backups: bool
    ) -> "Site":
        """Register the route, create the site, install apps and finish setup."""
        from pilot.core.site import Site

        route = None
        if via_wildcard:
            route = register_with_provider(self.bench, self.name)
        ssl = route.public_tls if route else should_enable_ssl(self.bench, self.name)
        origin_tls = route.origin_tls if route else ssl

        site = Site(
            SiteConfig(
                name=self.name,
                apps=self.apps,
                admin_password=self.admin_password,
                ssl=ssl,
                route=route,
            ),
            self.bench,
        )
        on_progress(f"Creating site '{self.name}'...")
        executor, asset_build = self.start_overlapped_asset_build(on_progress)
        wait_on_shutdown = True
        try:
            site.create(db_type=self.db_type)
            self.write_storage_credentials(site)
            self.write_email_sender_name(site)
            self.write_route_policy(site)
            self.finish(site, on_progress, asset_build=asset_build)
        except Exception as error:
            if asset_build is not None:
                self.attach_asset_build_error(asset_build, error)
            raise
        except BaseException:
            wait_on_shutdown = False
            raise
        finally:
            if executor is not None:
                executor.shutdown(wait=wait_on_shutdown, cancel_futures=True)
        if origin_tls:
            self.obtain_cert(site, on_progress)
        if schedule_backups:
            site.backups.enable_default_schedule()
        on_progress(f"\nSite '{self.name}' created successfully.")
        return site

    @staticmethod
    def attach_asset_build_error(asset_build: Future[None], error: Exception) -> None:
        """Wait for an overlapped asset build and note its failure when distinct from the primary error."""
        try:
            asset_build.result()
        except Exception as build_error:
            if build_error is not error:
                error.add_note(f"Overlapped asset build also failed: {build_error}")

    @staticmethod
    def can_overlap_asset_build() -> bool:
        """Whether this host has enough CPUs and free memory to overlap asset builds with site creation."""
        from pilot.core.build_memory import BUILD_SWAP_BELOW_MB, available_memory_mb, can_read_memory
        from pilot.managers.platform import HostPlatform

        if HostPlatform().available_cpu_count < MIN_OVERLAP_CPUS:
            return False
        return can_read_memory() and available_memory_mb() >= BUILD_SWAP_BELOW_MB + OVERLAP_SITE_RESERVE_MB

    def start_overlapped_asset_build(
        self, on_progress: Callable[[str], None]
    ) -> tuple[ThreadPoolExecutor | None, Future[None] | None]:
        """Start building missing app assets in the background when safe and needed."""
        if self.skip_assets or not self.can_overlap_asset_build():
            return None, None
        missing = self.missing_asset_apps()
        if not missing:
            return None, None
        on_progress("Building missing assets in parallel...")
        executor = ThreadPoolExecutor(max_workers=1)
        return executor, executor.submit(self.build_missing_assets, missing)

    def finish(
        self,
        site: "Site",
        on_progress: Callable[[str], None],
        *,
        asset_build: Future[None] | None = None,
    ) -> None:
        """The steps after the site is created, from installing its apps on."""
        self.install_apps(site, on_progress)
        self.write_pilot_communication_config(site)
        self.bench.write_common_site_config()
        site.enable_scheduler()
        if not self.skip_assets:
            if asset_build is not None:
                asset_build.result()
            else:
                self.build_missing_assets()
        self.add_to_hosts(site)
        self.reload_nginx()

    def write_email_sender_name(self, site: "Site") -> None:
        """Set the email sender name."""
        site.config_file.set_values({"email_sender_name": email_sender_name(site.config.name)})

    def write_storage_credentials(self, site: "Site") -> None:
        """Fill missing S3 connection fields without changing the site's storage selection."""
        s3 = self.bench.config.s3
        if not s3.is_configured:
            return
        defaults = {
            "access_key_id": s3.access_key,
            "secret_access_key": s3.secret_key,
            "bucket": s3.bucket,
            "region": s3.region,
            "endpoint_url": s3.endpoint_url,
        }
        with site.config_file.updating() as config:
            storage = config.setdefault("storage_driver_config", {})
            for field, value in defaults.items():
                # Explicit values, including empty ones, belong to the site.
                storage.setdefault(field, value)

    def write_route_policy(self, site: "Site") -> None:
        """Persist provider route metadata after site creation."""
        if not site.config.route:
            return
        from pilot.internal.private_files import PrivateFile

        path = site.path / "site_config.json"
        config = json.loads(path.read_text())
        config["ssl"] = site.config.route.public_tls
        config["route"] = site.config.route.to_dict()
        PrivateFile(path).write_text(json.dumps(config, indent=1))

    def install_apps(self, site: "Site", on_progress: Callable[[str], None]) -> None:
        """Install each app except the framework app, which site creation installs. Its processes start
        here, since the first site to use the framework is what makes them run."""
        framework = self.bench.config.framework_app.name
        if self.bench.processes.has_declarations([framework]):
            self.bench.processes.apply()
        for app_name in self.apps:
            if app_name == framework:
                continue
            on_progress(f"Installing app '{app_name}'...")
            site.install_app(self.bench.app(app_name))

    def write_pilot_communication_config(self, site: "Site") -> None:
        """Give the site a token to call Pilot, when the bench allows it."""
        from admin.backend.internal.session import Session
        from pilot.internal.private_files import PrivateFile

        if not self.bench.config.admin.allow_site_to_pilot_communication:
            # Dev sites stay unmarked so Frappe treats them as self-hosted.
            return
        config_path = site.path / "site_config.json"
        if not config_path.exists():
            return
        config = json.loads(config_path.read_text())
        config["pilot_endpoint"] = self.bench.admin_internal_endpoint
        config["cloud_server_url"] = self.bench.admin_endpoint
        config["cloud_settings_embed_url"] = self.bench.embed_endpoint
        config["pilot_auth_token"] = Session(self.bench).issue_pilot_token(site.config.name)
        PrivateFile(config_path).write_text(json.dumps(config, indent=1))

    def missing_asset_apps(self) -> list:
        """Installed bench apps whose built asset directory is missing."""
        assets_dir = self.bench.sites_path / "assets"
        return [
            app
            for app in self.bench.apps()
            if self.bench.is_app_installed(app.config.name) and not (assets_dir / app.config.name).exists()
        ]

    def build_missing_assets(self, apps: list | None = None) -> None:
        """Build the assets of apps that have none."""
        from pilot.managers.environment import PythonEnvManager

        targets = self.missing_asset_apps() if apps is None else apps
        if not targets:
            return
        manager = PythonEnvManager(self.bench)
        for app in targets:
            manager.build_assets_for_app(app)

    def add_to_hosts(self, site: "Site") -> None:
        """Add the site to /etc/hosts in development."""
        if self.bench.config.production.process_manager != "none":
            return

        from pilot.managers.platform import HostsFile

        HostsFile().add(site.config.name)

    def reload_nginx(self) -> None:
        """Reload nginx for the new site."""
        from pilot.managers.nginx import NginxManager

        NginxManager(self.bench).reload_for_site_change()

    def obtain_cert(self, site: "Site", on_progress: Callable[[str], None]) -> None:
        """Issue the site's certificate. A failure leaves the new site on HTTP, so the
        task does not fail and drop a site that works."""
        from pilot.exceptions import CommandError
        from pilot.managers.letsencrypt import LetsEncryptManager
        from pilot.managers.nginx import NginxManager

        if not self.bench.config.production.enabled:
            return
        if not self.bench.config.letsencrypt.email:
            on_progress(
                "No Let's Encrypt email is set, so the site stays on HTTP. Enable SSL from its settings."
            )
            return

        site.set_ssl(True)
        on_progress("Obtaining SSL certificate...")
        try:
            LetsEncryptManager(self.bench).obtain(site.config)
        except CommandError as error:
            site.set_ssl(False)
            on_progress(
                f"Could not obtain a certificate yet ({error}). The site stays on HTTP. "
                "Enable SSL from its settings once its DNS points to this server."
            )
            return
        NginxManager(self.bench).apply_config()


def validate_new_site(bench: "Bench", name: str, apps: list[str]) -> bool:
    """Raise when the site cannot be created; return whether a wildcard route serves it."""
    from pilot.core.adapters.domain_provider import DomainRouteProvider
    from pilot.core.bench.directory import BenchDirectory
    from pilot.internal.hostnames import matches_wildcard, normalize_host

    path = bench.sites_path / name
    if not path.is_symlink() and (path / "site_config.json").exists():
        raise BenchError(f"Site '{name}' already exists.")
    owner = BenchDirectory.siblings_of(bench.path).get_host_owner(name)
    if owner:
        raise BenchError(
            f"'{name}' is already used by bench '{owner}' (as a site or its admin domain). "
            f"All benches share one nginx, so hostnames must be unique."
        )
    # host_owner skips this bench; another of its sites may already answer to
    # the name as a custom domain, or hold it as a certificate lineage.
    if claimed_by := bench.site_claiming(name):
        raise BenchError(
            f"'{name}' is already claimed by this bench's site '{claimed_by}'. "
            f"All benches share one nginx, so hostnames must be unique."
        )
    if normalize_host(name) == normalize_host(bench.config.admin.domain):
        raise BenchError(
            f"Site '{name}' clashes with this bench's admin domain. "
            f"An admin domain must not match a site domain."
        )
    patterns = DomainRouteProvider.wildcard_domains()
    if patterns and not matches_wildcard(name, patterns):
        raise BenchError(f"Site name must match one of this bench's wildcard domains: {', '.join(patterns)}.")
    apps_txt = bench.sites_path / "apps.txt"
    installed = set(apps_txt.read_text().splitlines()) if apps_txt.exists() else set()
    for app in apps:
        if app not in installed:
            raise BenchError(f"App '{app}' is not installed. Run 'pilot get-app <repo>' first.")
    return bool(patterns)


def provision_from_backup(
    bench: "Bench",
    name: str,
    db_file: str,
    admin_password: str,
    public_files: str | None = None,
    private_files: str | None = None,
    on_progress: Callable[[str], None] = lambda message: None,
) -> "Site":
    """Create a site and restore it from a backup."""
    if not isinstance(admin_password, str) or not admin_password.strip():
        raise BenchError("Site Administrator password must not be empty.")
    from pilot.core.site import Site
    from pilot.core.site.apps import SiteApps

    site = Site.provision(bench, name, [], admin_password, on_progress=on_progress, schedule_backups=False)
    on_progress(f"Restoring backup: {db_file}")
    site.restore(db_file, public_files, private_files)
    # The restored database decides which apps the site runs.
    SiteApps(site).restore_installed_apps_copy()
    bench.processes.apply()
    site.backups.enable_default_schedule()
    return site


def should_enable_ssl(bench: "Bench", name: str) -> bool:
    """Whether the site gets SSL from Let's Encrypt."""
    from pilot.managers.letsencrypt import is_public_domain, letsencrypt_active

    return letsencrypt_active(bench) and is_public_domain(name)


def register_with_provider(bench: "Bench", name: str) -> "RoutePolicy | None":
    """Register a site hostname and return its provider route policy."""
    return bench.site(name).domains.register(name)
