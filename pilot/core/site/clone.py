from __future__ import annotations

import json
import os
import secrets
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pilot.config.site_access import SITE_ACCESS_KEY, SiteAccess
from pilot.core.bench.artifacts import BenchArtifacts
from pilot.core.site.provisioning import (
    SiteProvisioner,
    register_with_provider,
    should_enable_ssl,
    validate_new_site,
)
from pilot.exceptions import BenchError
from pilot.internal.atomic_file import exclusive_file_lock
from pilot.internal.private_files import PrivateFile
from pilot.internal.validators import validate_site_name
from pilot.managers.platform import HostsFile


class SiteClone:
    """Fresh independent database, uploads and credentials in a selected bench."""

    def __init__(self, source, destination, name: str, admin_password: str) -> None:
        self.source = source
        self.bench = destination
        self.name = name
        self.password = admin_password
        self.route_registered = False
        self.hosts_added = False
        self.nginx_changed = False
        self.database_started = False

    def validate(self) -> bool:
        """Raise when the clone cannot run."""
        self.validate_names()
        if not self.source.exists:
            raise BenchError("Source site does not exist.")
        if self.source.db_type not in ("mariadb", "postgres", "sqlite"):
            raise BenchError("Site cloning currently supports MariaDB, PostgreSQL, and SQLite.")
        if not self.password.strip():
            raise BenchError("Administrator password must not be empty.")
        if (self.bench.sites_path / self.name).exists():
            raise BenchError("Destination site directory already exists.")
        apps = self.source.database_state.installed_apps
        if apps is None:
            raise BenchError("Could not read the source site's installed apps.")
        return validate_new_site(self.bench, self.name, apps)

    def validate_names(self) -> None:
        """Raise when the source or new site name is invalid."""
        for name in (self.name, self.source.config.name):
            if error := validate_site_name(name):
                raise BenchError(error)

    def run(self, on_progress=print):
        """Clone the site; roll back what was created when a step fails."""
        from pilot.core.site.clone_database import SiteDatabaseClone

        with exclusive_file_lock(self.bench.path.parent / f"clone-site-{self.name}"):
            self.route_registered = False
            self.hosts_added = False
            self.nginx_changed = False
            self.database_started = False
            wildcard = self.validate()
            site = self.bench.site(self.name)
            config = self.site_config
            database = SiteDatabaseClone(self.source, site, config)
            site.path.mkdir(mode=0o700)
            try:
                return self.populate(site, database, wildcard, on_progress)
            except BaseException as error:
                self.rollback(site, database, error, on_progress)
                raise

    def populate(self, site, database, wildcard: bool, on_progress):
        """Register the route, copy the data and finish the new site."""
        from pilot.core.site.clone_runtime import CloneRuntime
        from pilot.core.site.login import site_url

        site.config.route = register_with_provider(self.bench, self.name) if wildcard else None
        self.route_registered = site.config.route is not None
        site.config.ssl = (
            site.config.route.public_tls if site.config.route else should_enable_ssl(self.bench, self.name)
        )
        config = database.config
        routing = {"ssl": site.config.ssl}
        if site.config.route:
            routing["route"] = site.config.route.to_dict()
        config["host_name"] = site_url(self.name, routing, self.bench.config)
        site.vpn_access.load_request_guard(SiteAccess.from_site_config(config))
        PrivateFile(site.path / "site_config.json").write_text(json.dumps(config, indent=2))
        self.prepare(site, database, on_progress)
        with CloneRuntime(self.bench, allow_existing=True):
            self.finish(site, on_progress)
        on_progress(f"Site '{self.name}' cloned with scheduler and outgoing mail disabled.")
        return site

    def prepare(self, site, database, on_progress) -> None:
        """Copy the database and files in parallel."""
        on_progress("Streaming source database into a new database")
        with ThreadPoolExecutor(max_workers=2) as executor:
            imported = executor.submit(self.import_database, database)
            on_progress("Copying public and private uploads")
            files = executor.submit(self.copy_files, site)
            error: BaseException | None = None
            for stage, job in (("Database import", imported), ("Upload copying", files)):
                try:
                    job.result()
                except BaseException as failure:
                    if error is None:
                        error = failure
                    else:
                        message = f"{stage} failed: {failure}"
                        error.add_note(message)
                        on_progress(message)
            if error is not None:
                raise error

    def import_database(self, database) -> None:
        """Copy the database."""
        self.database_started = True
        database.run()

    def rollback(self, site, database, error: BaseException, on_progress) -> None:
        """Remove the route, database and site that the failed clone created."""
        from pilot.core.site.drop import SiteDropper

        if self.route_registered:
            self.has_cleanup_succeeded(
                lambda: SiteDropper(site).release_domains([self.name]), error, on_progress
            )
        if self.hosts_added:
            self.has_cleanup_succeeded(lambda: HostsFile().remove(self.name), error, on_progress)
        database_clean = not self.database_started or self.has_cleanup_succeeded(
            database.cleanup, error, on_progress
        )
        if database_clean:
            self.has_cleanup_succeeded(lambda: shutil.rmtree(site.path), error, on_progress)
        if self.nginx_changed:
            from pilot.managers.nginx import NginxManager

            self.has_cleanup_succeeded(
                lambda: NginxManager(self.bench).reload_for_site_change(), error, on_progress
            )

    def has_cleanup_succeeded(self, operation, error: BaseException, on_progress) -> bool:
        """Run a cleanup step; on failure note the error and return False."""
        try:
            operation()
        except Exception as cleanup_error:
            error.add_note(f"Clone cleanup failed: {cleanup_error}")
            on_progress(f"Clone cleanup failed for {self.name}: {cleanup_error}")
            return False
        return True

    @property
    def site_config(self) -> dict:
        """The new site config with a new database name and password."""
        original = json.loads((self.source.path / "site_config.json").read_text())
        database = f"_{secrets.token_hex(8)}"
        engine = self.source.db_type
        config = {
            "db_type": engine,
            "db_name": database,
            "pause_scheduler": 1,
            "mute_emails": 1,
            "maintenance_mode": 1,
            "host_name": f"http://{self.name}:{self.bench.config.http_port}",
            **self.server_config_fields(engine, database),
        }
        if SITE_ACCESS_KEY in original:
            config[SITE_ACCESS_KEY] = original[SITE_ACCESS_KEY]
        if original.get("encryption_key"):
            config["encryption_key"] = original["encryption_key"]
        return config

    def server_config_fields(self, engine: str, database: str) -> dict:
        """Database server credentials and address for server-backed engines."""
        if engine == "sqlite":
            return {}
        settings = getattr(self.bench.config, engine)
        host = settings.host
        if engine == "mariadb":
            from pilot.managers.database import MariaDBManager

            host = MariaDBManager(settings).site_host
        return {
            "db_user": database,
            "db_password": secrets.token_urlsafe(24),
            "db_host": host,
            "db_port": settings.port,
        }

    def copy_files(self, site) -> None:
        """Copy the site's files, backups and other directories."""
        for relative in ("public/files", "private/files", "private/backups", "logs", "locks"):
            (site.path / relative).mkdir(parents=True, exist_ok=True)
        for relative in ("public/files", "private/files"):
            source = self.source.path / relative
            if source.is_dir():
                self.validate_upload_links(source)
                BenchArtifacts.copy_directory(source, site.path / relative)
        BenchArtifacts.relocate_links(self.source.path.resolve(), site.path.resolve())
        # The source stays live during the copy, so a link can appear after the first check.
        for relative in ("public/files", "private/files"):
            self.validate_upload_links(site.path / relative)

    @staticmethod
    def validate_upload_links(root: Path) -> None:
        """Raise when the upload directory holds symlinks."""
        if root.is_symlink():
            raise BenchError(f"Source upload directory is a symlink: {root}")
        for directory, directories, files in os.walk(root):
            for name in [*directories, *files]:
                path = Path(directory) / name
                if not path.is_symlink():
                    continue
                try:
                    internal = path.resolve(strict=True).is_relative_to(root.resolve())
                except (OSError, RuntimeError):
                    internal = False
                if not internal:
                    raise BenchError(f"Upload symlink escapes its upload directory: {path}")

    def finish(self, site, on_progress) -> None:
        """Set the admin password and finish provisioning the new site."""
        from pilot.core.site.commands import SiteCommands

        provisioner = SiteProvisioner(self.bench, self.name, [], self.password)
        SiteCommands(site).set_admin_password(self.password)
        provisioner.write_route_policy(site)
        provisioner.write_pilot_communication_config(site)
        self.bench.write_common_site_config()
        if self.bench.config.production.process_manager == "none":
            self.hosts_added = not HostsFile().has_entry(self.name)
        provisioner.add_to_hosts(site)
        self.nginx_changed = True
        provisioner.reload_nginx()
        origin_tls = site.config.route.origin_tls if site.config.route else site.config.ssl
        if origin_tls:
            provisioner.obtain_cert(site, on_progress)
        site.set_maintenance_settings({"maintenance_mode": 0, "pause_scheduler": 1})
