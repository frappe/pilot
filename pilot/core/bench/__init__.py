from __future__ import annotations

import logging
from collections.abc import Callable
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.config import BenchConfig
from pilot.config.country import DEFAULT_COUNTRY, validate_country
from pilot.exceptions import BenchError, DatabaseError

if TYPE_CHECKING:
    from pilot.config import S3Config, SiteConfig
    from pilot.core.app import App, NewAppOptions, RevisionPin
    from pilot.core.bench.backups import BenchBackups
    from pilot.core.bench.certificates import BenchCertificates
    from pilot.core.bench.hostname_aliases import HostnameAliases
    from pilot.core.bench.migration.store import MigrationStore
    from pilot.core.bench.processes import BenchProcesses
    from pilot.core.bench.site_aliases import SiteAliases
    from pilot.core.bench.site_templates import SiteTemplates
    from pilot.core.bench.storage import BenchStorage
    from pilot.core.database import Database
    from pilot.core.notification import NotificationStore
    from pilot.core.notification.notifier import Notifier
    from pilot.core.site import Site
    from pilot.core.site.storage import SiteStorageCollector
    from pilot.tasks import TaskRunner


class Bench:
    def __init__(
        self,
        config_or_path: BenchConfig | str | Path,
        path: str | Path | None = None,
    ) -> None:
        if isinstance(config_or_path, BenchConfig):
            if path is None:
                raise TypeError("Bench(config, path) requires a bench path.")
            config = config_or_path
            bench_path = Path(path)
        else:
            if path is not None:
                raise TypeError("Use Bench(config, path) or Bench(path_or_name).")
            bench_path = self._resolve_path(config_or_path)
            config = BenchConfig.read(bench_path)

        self.config = config
        self.path = bench_path
        self._db: "Database | None" = None

    @staticmethod
    def _resolve_path(path_or_name: str | Path) -> Path:
        """The bench path for a path, or for a bench name under the benches directory."""
        path = Path(path_or_name).expanduser()
        if isinstance(path_or_name, Path) or path.is_absolute() or path.parent != Path("."):
            return path.absolute()

        from pilot.core.server import Server

        return Server().benches_dir / path

    @classmethod
    def create_at(
        cls,
        target_directory: Path,
        name: str,
        process_manager: str = "",
        admin_domain: str = "",
        admin_tls: bool | None = None,
        db_type: str = "mariadb",
        admin_password: str = "",
        configure: Callable[[BenchConfig], None] | None = None,
        on_progress: Callable[[str], None] = lambda message: None,
        frappe_branch: str | None = None,
    ) -> "Bench":
        """Create the bench directory and bench.toml. `configure` adjusts the new
        config before it is written."""
        from pilot.core.bench.creator import BenchCreator

        return BenchCreator(
            target_directory,
            name,
            frappe_branch=frappe_branch,
            process_manager=process_manager,
            admin_domain=admin_domain,
            admin_tls=admin_tls,
            db_type=db_type,
            admin_password=admin_password,
            configure=configure,
        ).run(on_progress)

    @property
    def db(self) -> "Database":
        """The bench database connection, created on first use."""
        if self._db is None:
            from pilot.core.database import make_database

            self._db = make_database(self.config)
        return self._db

    def require_database_server(self, db_type: str | None = None) -> None:
        """Raise when a site on `db_type`, the bench's engine by default, needs a server this host does not
        have yet."""
        from pilot.managers.database.unassigned_mariadb import NO_DATABASE_SERVER

        if (db_type or self.config.db_type) == "mariadb" and self.config.mariadb.unassigned:
            raise DatabaseError(NO_DATABASE_SERVER)

    def clone(self, name: str, on_progress=print, *, branch="default", app_branches=None) -> "Bench":
        """Clone this bench under a new name."""
        from pilot.core.bench.cloning.bench import BenchClone

        return BenchClone(self, name, branch, app_branches).run(on_progress)

    def get_clone_branch_options(self, app_name: str) -> dict:
        """The branch choices for cloning one app."""
        from pilot.core.bench.cloning.branches import get_branch_options
        from pilot.integrations.git import auth_config_for

        app = next((app for app in self.apps() if app.config.name == app_name), None)
        if app is None:
            raise BenchError(f"Unknown app: {app_name}")
        return get_branch_options(app.path, auth_config_for(self.path, app.config.repo))

    @cached_property
    def tasks(self) -> "TaskRunner":
        """The bench task runner."""
        from pilot.tasks import TaskRunner

        return TaskRunner(self.path)

    @cached_property
    def migrations(self) -> "MigrationStore":
        """The bench migration store."""
        from pilot.core.bench.migration.store import MigrationStore

        return MigrationStore(self)

    @cached_property
    def processes(self) -> "BenchProcesses":
        """The bench processes."""
        from pilot.core.bench.processes import BenchProcesses

        return BenchProcesses(self)

    @cached_property
    def site_aliases(self) -> "SiteAliases":
        """The bench site aliases."""
        from pilot.core.bench.site_aliases import SiteAliases

        return SiteAliases(self)

    @cached_property
    def site_templates(self) -> "SiteTemplates":
        """The app selections saved for new sites."""
        from pilot.core.bench.site_templates import SiteTemplates

        return SiteTemplates(self)

    @cached_property
    def backups(self) -> "BenchBackups":
        """The bench backup schedule."""
        from pilot.core.bench.backups import BenchBackups

        return BenchBackups(self)

    @cached_property
    def certificates(self) -> "BenchCertificates":
        """The bench certificate records."""
        from pilot.core.bench.certificates import BenchCertificates

        return BenchCertificates(self)

    @cached_property
    def notifications(self) -> "NotificationStore":
        """The bench notification feed."""
        from pilot.core.notification import NotificationStore

        return NotificationStore(self.logs_path)

    @cached_property
    def hostname_aliases(self) -> "HostnameAliases":
        """The bench hostname aliases."""
        from pilot.core.bench.hostname_aliases import HostnameAliases

        return HostnameAliases(self)

    @cached_property
    def storage(self) -> "BenchStorage":
        """The bench folder's storage breakdown."""
        from pilot.core.bench.storage import BenchStorage

        return BenchStorage(self)

    @cached_property
    def site_storage(self) -> "SiteStorageCollector":
        """The site storage usage collector."""
        from pilot.core.site.storage import SiteStorageCollector

        return SiteStorageCollector(self)

    @property
    def apps_path(self) -> Path:
        """The apps directory."""
        return self.path / "apps"

    @property
    def staging_path(self) -> Path:
        """Where apps are cloned and validated before they enter apps/."""
        return self.path / ".staging"

    @property
    def notifier(self) -> Notifier:
        """Sends this bench's events to its webhooks, mail and Central."""
        from pilot.core.notification.notifier import Notifier

        return Notifier(self)

    @property
    def sites_path(self) -> Path:
        """The sites directory."""
        return self.path / "sites"

    @property
    def env_path(self) -> Path:
        """The Python virtual environment directory."""
        return self.path / "env"

    @property
    def logs_path(self) -> Path:
        """The logs directory."""
        return self.path / "logs"

    @property
    def config_path(self) -> Path:
        """The generated config directory."""
        return self.path / "config"

    @property
    def uploads_path(self) -> Path:
        """Where uploaded backups wait for the restore that removes them."""
        return self.path / "tmp" / "uploads"

    @property
    def restores_path(self) -> Path:
        """Where a restore keeps the backup files it downloads, in a directory named after its task."""
        return self.path / "tmp" / "restores"

    @property
    def pids_path(self) -> Path:
        """The pid files directory."""
        return self.path / "pids"

    @property
    def python(self) -> Path:
        """The bench Python interpreter."""
        return self.env_path / "bin" / "python"

    @property
    def is_initialized(self) -> bool:
        """Whether setup finished: the environment exists and no setup is in progress."""
        return self.python.exists() and not (self.path / ".initializing").exists()

    @property
    def python_version(self) -> tuple[int, ...]:
        """The venv's Python from pyvenv.cfg (`version_info` from uv, `version` from venv); () if unknown."""
        try:
            lines = (self.env_path / "pyvenv.cfg").read_text().splitlines()
        except OSError:
            return ()
        values = dict(line.split("=", 1) for line in lines if "=" in line)
        values = {key.strip(): value.strip() for key, value in values.items()}
        text = values.get("version_info") or values.get("version") or ""
        try:
            return tuple(int(part) for part in text.split(".")[:2])
        except ValueError:
            return ()

    @property
    def python_argv(self) -> list[str]:
        """The venv Python for a run outside the sandbox. Pilot runs it in sites/, which a workload can
        write, and Python puts the working directory first on sys.path, so a planted sites/frappe/ would
        replace Frappe. -P leaves it out; Python 3.10 has no -P, and the sandbox refuses it.

        On a sandboxed bench the run starts through `unsandboxed_entry.py`, so Frappe follows no link that
        the workload planted where Frappe writes its logs."""
        if self.python_version < (3, 11):
            return [str(self.python)]
        if not self.is_workload_sandboxed:
            return [str(self.python), "-P"]
        from pilot.managers.processes import unsandboxed_entry

        return [str(self.python), "-P", unsandboxed_entry.__file__, str(self.path)]

    @property
    def is_workload_sandboxed(self) -> bool:
        """Whether systemd runs the workload in the sandbox, as the units Pilot wrote say."""
        if self.config.production.process_manager != "systemd":
            return False
        from pilot.managers.processes.systemd import SystemdProcessManager

        return SystemdProcessManager(self).is_sandboxed

    @property
    def frappe_call(self) -> list[str]:
        """Command prefix to invoke frappe's bench helper via the venv Python."""
        return [*self.python_argv, "-m", "frappe.utils.bench_helper"]

    @property
    def has_app_disabling(self) -> bool:
        """Whether this bench's Frappe can disable apps instead of uninstalling."""
        return any(site.database_state.has_app_disabling for site in self.sites())

    def get_db_root_args(self, db_type: str) -> list[str]:
        """The bench new-site arguments for the database root user."""
        from pilot.core.bench.config_files import BenchConfigFiles

        return BenchConfigFiles(self).get_db_root_args(db_type)

    @property
    def postgres_root_password(self) -> str:
        """The PostgreSQL root password."""
        from pilot.core.bench.config_files import BenchConfigFiles

        return BenchConfigFiles(self).postgres_root_password

    def app(self, name: str) -> "App":
        """The app with this name."""
        from pilot.core.bench.inventory import BenchInventory

        return BenchInventory(self).app(name)

    def new_app(
        self, app_name: str, options: "NewAppOptions | None" = None, on_progress=lambda message: None
    ) -> "App":
        """Create a new app in this bench."""
        from pilot.core.app import App

        return App.scaffold(self, app_name, options, on_progress=on_progress)

    def apps(self) -> list["App"]:
        """Every app in bench.toml."""
        from pilot.core.bench.inventory import BenchInventory

        return BenchInventory(self).apps()

    def registered_apps(self) -> list[str]:
        """The app names in sites/apps.txt."""
        from pilot.core.bench.inventory import BenchInventory

        return BenchInventory(self).registered_apps()

    def is_app_installed(self, name: str) -> bool:
        """Whether the app is installed in the bench environment."""
        from pilot.core.bench.inventory import BenchInventory

        return BenchInventory(self).is_app_installed(name)

    def init_apps(self) -> list["App"]:
        """The apps a new bench sets up first."""
        from pilot.core.bench.inventory import BenchInventory

        return BenchInventory(self).init_apps()

    def sites(self) -> list["Site"]:
        """Every site in the bench."""
        from pilot.core.bench.inventory import BenchInventory

        return BenchInventory(self).sites()

    def site(self, name: str) -> "Site":
        """The site with this name."""
        from pilot.config import SiteConfig
        from pilot.core.site import Site

        return Site(SiteConfig(name=name, apps=[]), self)

    def create_directories(self) -> None:
        """Create the bench directories."""
        for directory in [
            self.apps_path,
            self.sites_path,
            self.sites_path / "assets",
            self.logs_path,
            self.config_path,
            self.pids_path,
        ]:
            directory.mkdir(parents=True, exist_ok=True)

    def write_apps_txt(self) -> None:
        """Write sites/apps.txt from the installed apps."""
        from pilot.core.bench.inventory import BenchInventory

        BenchInventory(self).write_apps_txt()

    def set_maintenance_mode(self, enabled: bool) -> None:
        """Turn maintenance mode on or off for every site."""
        from pilot.core.bench.config_files import BenchConfigFiles

        BenchConfigFiles(self).set_maintenance_mode(enabled)

    def sync_s3_credentials(self, s3_config: S3Config):
        """Write the backup storage credentials to the common config."""
        from pilot.core.bench.config_files import BenchConfigFiles

        BenchConfigFiles(self).sync_s3_credentials(s3_config)

    def write_common_site_config(self) -> None:
        """Write the managed keys to common_site_config.json."""
        from pilot.core.bench.config_files import BenchConfigFiles

        BenchConfigFiles(self).write_common_site_config()

    @property
    def public_common_site_config(self) -> dict:
        """The common config keys a user may see and edit."""
        from pilot.core.bench.config_files import BenchConfigFiles

        return BenchConfigFiles(self).public_common_site_config

    def update_public_common_site_config(self, patch: dict) -> dict:
        """Apply a patch to the editable common config."""
        from pilot.core.bench.config_files import BenchConfigFiles

        return BenchConfigFiles(self).update_public_common_site_config(patch)

    def restart(self):
        """Restart bench in case we are running in production"""
        self.restart_processes()

    def start(self, on_progress: Callable[[str], None] = lambda message: None) -> None:
        """Start the bench processes."""
        from pilot.core.bench.runtime import BenchRuntime

        BenchRuntime(self).start(on_progress)

    def stop(self, on_progress: Callable[[str], None] = lambda message: None) -> None:
        """Stop the bench processes."""
        from pilot.core.bench.runtime import BenchRuntime

        BenchRuntime(self).stop(on_progress)

    def restart_workload(
        self,
        include_admin: bool = False,
        on_progress: Callable[[str], None] = lambda message: None,
    ) -> None:
        """Restart the workload processes, and the Admin when asked."""
        from pilot.core.bench.runtime import BenchRuntime

        BenchRuntime(self).restart_workload(include_admin, on_progress)

    def run_production_action(self, action: str) -> None:
        """Run a production process action, such as start or stop."""
        from pilot.core.bench.runtime import BenchRuntime

        BenchRuntime(self).run_production_action(action)

    def rebuild_runtime_config(self) -> None:
        """Regenerate the runtime configs."""
        from pilot.core.bench.runtime import BenchRuntime

        BenchRuntime(self).rebuild_config()

    def rebuild_assets(self, apps: list[str] | None = None, force: bool = False) -> None:
        """Build the assets for some or all apps."""
        from pilot.core.bench.runtime import BenchRuntime

        BenchRuntime(self).rebuild_assets(apps, force)

    def install_requirements(self, on_progress: Callable[[str], None] = lambda message: None) -> None:
        """Install every app's Python and node requirements."""
        from pilot.core.bench.runtime import BenchRuntime

        BenchRuntime(self).install_requirements(on_progress)

    @property
    def supports_lite_mode(self) -> bool:
        """Whether this bench's frappe ships the one process lite mode runs."""
        return (self.apps_path / "frappe" / "frappe" / "runner.py").is_file()

    @property
    def has_renamed_blob_relocation(self) -> bool:
        """Whether this bench's Frappe can move a renamed site's stored files."""
        relocate = self.apps_path / "frappe" / "frappe" / "storage" / "relocate.py"
        return relocate.is_file() and "def relocate_renamed_site_blobs(" in relocate.read_text()

    @property
    def has_runner_socket_support(self) -> bool:
        """Whether lite mode's process serves on a socket systemd passes it. An older one binds
        the port itself, which a socket already holding it would refuse."""
        runner = self.apps_path / "frappe" / "frappe" / "runner.py"
        return runner.is_file() and "LISTEN_FDS" in runner.read_text()

    @property
    def has_python_reloader(self) -> bool:
        """Whether dev processes reload on Python changes: `reload_python` is on and watchdog is installed."""
        from pilot.internal.host_resources import InstalledPackages

        return self.config.reload_python and bool(InstalledPackages(self.env_path).get_version("watchdog"))

    @property
    def is_lite_mode(self) -> bool:
        """Whether lite mode is enabled and supported by Frappe."""
        return self.config.lite_mode.enabled and self.supports_lite_mode

    @property
    def realtime_port(self) -> int:
        """Where realtime answers. Lite serves it from the web process."""
        return self.config.http_port if self.is_lite_mode else self.config.socketio_port

    @property
    def realtime_socket(self) -> Path | None:
        """The Unix socket production realtime listens on, or None where it uses its TCP port."""
        socket = self.realtime_socket_path
        node_utils = self.apps_path / "frappe" / "node_utils.js"
        if socket is None or not node_utils.exists() or "FRAPPE_SOCKETIO_UDS" not in node_utils.read_text():
            return None
        return socket

    @property
    def realtime_socket_path(self) -> Path | None:
        """Where production realtime listens when Frappe supports a Unix socket. None for lite
        mode, the Python backend and supervisor."""
        if self.is_lite_mode or self.config.socketio_backend != "node":
            return None
        if self.config.production.process_manager != "systemd":
            return None
        socket = self.config_path / "socketio.sock"
        # The kernel caps a Unix socket path at 108 bytes.
        return socket if len(bytes(socket)) < 108 else None

    def enforce_lite_mode_rules(self) -> bool:
        """Reconcile bench.toml with what lite mode can actually do here."""
        if not self.config.lite_mode.enabled:
            return False
        if not self.supports_lite_mode:
            self.audit_action("lite_mode_disabled", {"reason": "frappe has no runner"})
            self.config.lite_mode.enabled = False
            self.config.write(self.path)
            return True
        groups = len(self.config.workers.groups)
        if groups == 1:
            return False
        # One pool cannot hold a count per set of queues.
        self.audit_action("worker_groups_collapsed", {"reason": "lite mode", "groups": groups})
        self.config.workers.collapse()
        self.config.write(self.path)
        return True

    def audit_action(self, category: str, fields: dict) -> None:
        """Record a best-effort bench-level audit entry."""
        from pilot.core.bench.audit_log import AuditLog, audit_context

        try:
            AuditLog(self).append(category, {**audit_context(), **fields})
        except Exception as exc:
            logging.warning("Audit log update skipped: %s", exc)

    def apply_saved_settings(
        self,
        old_restart: dict,
        old_firewall: dict,
        old_waf: dict,
        old_s3_config: dict,
        old_proxy: dict,
    ) -> tuple[bool, str | None]:
        """Apply what changed in the saved settings; return (restarted, WAF warning)."""
        from pilot.core.bench.settings import BenchSettings

        return BenchSettings(self).apply_saved_settings(
            old_restart,
            old_firewall,
            old_waf,
            old_s3_config,
            old_proxy,
        )

    def get_cloudflare_status(self) -> dict:
        """The edge proxy and which site domains resolve to Cloudflare."""
        from pilot.core.bench.settings import BenchSettings

        return BenchSettings(self).get_cloudflare_status()

    def restart_processes(self) -> None:
        """Restart the production processes."""
        from pilot.core.bench.production import BenchProduction

        BenchProduction(self).restart_processes()

    def rebuild_process_set(
        self, on_progress: Callable[[str], None] = lambda message: None, start: bool = True
    ) -> None:
        """Reinstall the production process units for the current process set. Without `start` the workload
        stays stopped."""
        from pilot.core.bench.production import BenchProduction

        BenchProduction(self).rebuild_process_set(on_progress, start=start)

    def remove_production(self, on_progress: Callable[[str], None] = lambda message: None) -> None:
        """Remove the production setup."""
        from pilot.core.bench.production import BenchProduction

        BenchProduction(self).remove_production(on_progress)

    def drop(self, on_progress: Callable[[str], None] = lambda message: None) -> None:
        """Delete the bench and its production setup; it must have no sites."""
        from pilot.core.bench.production import BenchProduction

        BenchProduction(self).drop(on_progress)

    def ensure_no_sites(self) -> None:
        """Raise when the bench still has sites."""
        sites = self.sites()
        if sites:
            listed = ", ".join(s.config.name for s in sites)
            raise BenchError(
                f"Bench '{self.config.name}' still has {len(sites)} site(s): {listed}. "
                f"Drop them first, then retry."
            )

    def setup_nginx(self, on_progress: Callable[[str], None] = lambda message: None) -> None:
        """Write and install the nginx config for this production bench."""
        from pilot.core.bench.production import BenchProduction

        BenchProduction(self).setup_nginx(on_progress)

    def resolve_site_name(self, host: str) -> str | None:
        """Return the directory name of the site that answers to this host."""
        from pilot.internal.site_paths import site_exists

        if site_exists(self.path, host):
            return host
        return self.site_claiming(host)

    def site_claiming(self, host: str, ignoring: str = "") -> str | None:
        """Return the site claiming host, excluding one optional site."""
        from pilot.internal.hostnames import normalize_host

        target = normalize_host(host)
        if not target:
            return None
        skip = normalize_host(ignoring) if ignoring else ""
        pending_owner = self.site_aliases.pending_owner(target)
        if pending_owner and normalize_host(pending_owner) != skip:
            return pending_owner
        for site in self.sites():
            if skip and normalize_host(site.config.name) == skip:
                continue
            # A pinned lineage also claims its hostname across the host.
            claimed = {normalize_host(domain) for domain in site.config.all_domains}
            if site.config.cert_name:
                claimed.add(normalize_host(site.config.cert_name))
            if target in claimed:
                return site.config.name
        return None

    def certificate_name(self, site: "SiteConfig") -> str:
        """Return the certbot lineage this site may use."""
        from pilot.core.bench.directory import BenchDirectory
        from pilot.internal.hostnames import normalize_host

        pinned = site.certificate_name
        if pinned == site.name:
            return pinned
        if normalize_host(pinned) == normalize_host(self.config.admin.domain):
            return site.name
        siblings = BenchDirectory.siblings_of(self.path)
        if self.site_claiming(pinned, ignoring=site.name) or siblings.get_host_owner(pinned):
            return site.name
        return pinned

    def clear_cache(self) -> None:
        """Drop Frappe's cached config and assets for every site in this bench."""
        from pilot.internal.command import run_command

        if not self.sites():
            return

        run_command(
            [*self.frappe_call, "frappe", "--site", "all", "clear-cache"],
            cwd=self.sites_path,
            timeout=120,
        )

    @property
    def admin_internal_endpoint(self) -> str:
        """The loopback admin URL a site stores as `pilot_endpoint`."""

        if not self.config.production.enabled:
            return self.config.admin_url
        return f"http://127.0.0.1:{self.config.admin.internal_port}"

    @property
    def embed_endpoint(self) -> str:
        """The path the sites embed the Admin from."""
        return "/_pilot" if self.config.production.enabled else self.admin_endpoint

    def configure_site_embeds(self) -> None:
        """Update managed sites after nginx starts serving same-origin embed assets."""
        import json

        from pilot.internal.atomic_file import exclusive_file_lock, replace_private_text_locked

        paths = [
            self.sites_path / "common_site_config.json",
            *sorted(self.sites_path.glob("*/site_config.json")),
        ]
        managed = False
        for path in paths:
            if not path.is_file() or path.is_symlink() or path.parent.is_symlink():
                continue
            with exclusive_file_lock(path):
                config = json.loads(path.read_text())
                if not (config.get("pilot_endpoint") or config.get("cloud_settings_embed_url")):
                    continue
                managed = True
                if config.get("cloud_settings_embed_url") != self.embed_endpoint:
                    config["cloud_settings_embed_url"] = self.embed_endpoint
                    replace_private_text_locked(path, json.dumps(config, indent=2))
        # Retry cache invalidation even when an earlier attempt already wrote the files.
        if managed:
            self.clear_cache()

    @property
    def admin_endpoint(self) -> str:
        """The public admin URL that a browser on a site reaches."""
        from pilot.core.adapters.domain_provider import DomainRouteProvider
        from pilot.internal.hostnames import matches_wildcard

        admin = self.config.admin
        url = self.config.admin_url
        if admin.route or not self.config.production.enabled or not admin.domain:
            return url
        patterns = DomainRouteProvider.wildcard_domains()
        return f"https://{admin.domain}" if matches_wildcard(admin.domain, patterns) else url

    def change_admin_domain(
        self,
        domain: str,
        tls: bool | None = None,
        on_progress: Callable[[str], None] = lambda message: None,
    ) -> None:
        """Move the Admin to a new domain."""
        from pilot.core.bench.admin_domain import AdminDomainChange

        AdminDomainChange(self, domain, tls).run(on_progress)

    def setup_remote_database(
        self,
        host: str,
        agent_token: str,
        port: int = 3306,
        agent_port: int = 7781,
        admin_user: str = "pilot",
        on_progress: Callable[[str], None] = lambda message: None,
        migrate: bool = False,
        delete_local_data: bool = False,
    ) -> None:
        """Move this bench's host, with every bench on it, to a MariaDB on its own VM that Pilot manages through
        the Pilot agent. `migrate` copies the sites' databases there first."""
        from pilot.core.bench.directory import BenchDirectory
        from pilot.core.bench.remote_database import RemoteDatabaseSetup

        # This bench object is in the list, so it holds the new server once the move is done.
        others = [Bench(path) for path, _ in BenchDirectory.siblings_of(self.path).iter_configs()]
        RemoteDatabaseSetup(
            self.path.parent,
            [self, *others],
            host,
            agent_token,
            port,
            agent_port,
            admin_user,
            migrate,
            delete_local_data,
        ).run(on_progress)

    def setup_central(
        self,
        admin_pattern: str = "",
        site_pattern: str = "",
        redirect: bool = False,
        rebootstrap: bool = False,
        on_progress: Callable[[str], None] = lambda message: None,
    ) -> None:
        """Enable Central management with its Admin and site alias patterns."""
        from pilot.core.bench.central import CentralSetup

        CentralSetup(self, admin_pattern, site_pattern, redirect, rebootstrap).run(on_progress)

    def remove_central(self, on_progress: Callable[[str], None] = lambda message: None) -> None:
        """Disable Central management and remove its hostname aliases."""
        from pilot.core.bench.central import CentralSetup

        CentralSetup(self).disable(on_progress)

    def setup_letsencrypt(self, on_progress: Callable[[str], None] = lambda message: None) -> None:
        """Issue Let's Encrypt certificates for the bench domains."""
        from pilot.core.bench.production import BenchProduction

        BenchProduction(self).setup_letsencrypt(on_progress)

    def issue_setup_link(self) -> str:
        """Issue a short-lived setup-wizard sign-in token."""
        from admin.backend.internal.session import Session

        return Session(self).issue_setup_link_token()

    @property
    def country(self) -> str:
        """This bench's own country, else the server's, else India."""
        return self.config.country or self.config.server_country or DEFAULT_COUNTRY

    def choose_country(self, country: str) -> None:
        """Pick the country; it is fixed once the bench is initialised."""
        validate_country(country)
        if self.is_initialized:
            if country != self.country:
                raise BenchError(f"This bench's country is already {self.country} and cannot be changed.")
            return
        self.config.country = country
        self.config.write(self.path)

    def settle_country(self) -> None:
        """Give the server this bench's country when it has none; keep only a different one here."""
        config = self.config
        if not config.country:
            return
        if not config.server_country:
            config.server_country, config.country = config.country, ""
        elif config.country == config.server_country:
            config.country = ""
        else:
            return
        config.write(self.path)

    def initialize(
        self, commit: str = "", skip_frontend: bool = False, on_progress: Callable[[str], None] = lambda message: None
    ) -> None:
        """Set up the bench from bench.toml; `commit` pins the framework app."""
        from pilot.core.bench.initializer import BenchInitializer

        BenchInitializer(self, commit, skip_frontend=skip_frontend).run(on_progress)

    def setup_production(
        self,
        process_manager: str | None = None,
        admin_domain: str | None = None,
        admin_tls: bool | None = None,
        letsencrypt_email: str | None = None,
        best_effort_tls: bool = False,
        on_progress: Callable[[str], None] = lambda message: None,
    ) -> None:
        """Deploy the bench to production."""
        from pilot.core.bench.production import BenchProduction

        BenchProduction(self).setup_production(
            process_manager=process_manager,
            admin_domain=admin_domain,
            admin_tls=admin_tls,
            letsencrypt_email=letsencrypt_email,
            best_effort_tls=best_effort_tls,
            on_progress=on_progress,
        )

    def reload_workers(self, web_only: bool = False, raises: bool = False):
        """Reload the workers, or only the web workers; print the error and raise only when asked."""
        from pilot.managers.processes.local import ProcessManager

        try:
            ProcessManager.for_bench(self).reload_workers(web_only)
        except Exception as e:
            print(f"Failed to reload workers: {e}")
            if raises:
                raise

    def _update_apps(
        self,
        apps_filter: set | None,
        on_progress: Callable[[str], None],
        pins: dict[str, RevisionPin] | None = None,
        on_app: Callable[[str, str], None] = lambda name, status: None,
    ) -> None:
        """Update the apps, optionally to pinned revisions."""
        from pilot.core.bench.update import BenchUpdater

        BenchUpdater(self).update_apps(apps_filter, on_progress, pins, on_app)

    def _reinstall_apps(
        self,
        apps_filter: set | None,
        on_progress: Callable[[str], None],
        on_app: Callable[[str, str], None] = lambda name, status: None,
    ) -> None:
        """Reinstall the apps into the environment."""
        from pilot.core.bench.update import BenchUpdater

        BenchUpdater(self).reinstall_apps(apps_filter, on_progress, on_app)

    def _rebuild_assets(
        self,
        apps_filter: set | None,
        on_progress: Callable[[str], None],
        on_app: Callable[[str, str], None] = lambda name, status: None,
    ) -> None:
        """Rebuild the assets of the apps."""
        from pilot.core.bench.update import BenchUpdater

        BenchUpdater(self).rebuild_assets(apps_filter, on_progress, on_app)
