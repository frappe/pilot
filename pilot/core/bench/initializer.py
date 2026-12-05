from __future__ import annotations

import shutil
from collections.abc import Callable
from typing import TYPE_CHECKING

from pilot.config.common_site_config import update_common_site_config
from pilot.exceptions import BenchError
from pilot.internal.atomic_file import OVERWRITE_JOURNAL

if TYPE_CHECKING:
    from pilot.core.bench import Bench

# `tasks` is left out: the task store creates it.


class BenchInitializer:
    """Initializes a fresh bench and rolls back partial setup on failure."""

    def __init__(
        self,
        bench: "Bench",
        commit: str = "",
        skip_frontend: bool = False,
        *,
        ephemeral_database: bool = False,
    ) -> None:
        self.bench = bench
        self.commit = commit
        self.skip_frontend = skip_frontend
        self.ephemeral_database = ephemeral_database
        self._rollback_actions: list[tuple[str, Callable[[], None]]] = []
        self._created_directories: list[str] = []

    def run(self, on_progress: Callable[[str], None] = lambda message: None) -> None:
        """Set up the bench, rolling back what it created when a step fails."""
        if self.skip_frontend and self.bench.config.production.enabled:
            raise BenchError("Cannot skip frontend setup on a production bench.")
        marker = self.bench.path / ".initializing"
        if not self.bench.is_initialized:
            marker.touch(mode=0o600)
        try:
            self._run_steps(on_progress)
        except Exception as exc:
            on_progress(f"\nError: {exc}")
            self._rollback(on_progress)
            raise
        marker.unlink(missing_ok=True)

    def _run_steps(self, on_progress: Callable[[str], None]) -> None:
        """Run each setup step in order."""
        from pilot.managers.environment import PythonEnvManager

        python_env_manager = PythonEnvManager(self.bench)

        # Production deployment (process manager, nginx, TLS) is intentionally
        # NOT done here - it's a separate `pilot setup production` step. Pilot
        # init never needs root: system packages/services are installed once
        # by install.sh, and MariaDB/PostgreSQL run as a rootless per-user
        # server (see MariaDBManager/PostgresManager).
        steps: list[tuple[str, Callable[[], None]]] = [
            ("Validate bench.toml", self.bench.config.validate),
            ("Save country", self.bench.settle_country),
            ("Ensure admin password", self._ensure_admin_password),
            ("Ensure database credentials", self._ensure_database_credentials),
            ("Install system packages", self._install_system_packages),
            ("Create bench directory structure", self._create_bench_structure),
            ("Create Python virtualenv", lambda: self._create_virtualenv(python_env_manager)),
            (
                "Clone and install framework app",
                lambda: self._install_framework_apps(python_env_manager, on_progress),
            ),
            ("Install Node.js", python_env_manager.install_node),
        ]
        if not self.skip_frontend:
            # Skipped with --skip-frontend: the asset build installs them on fallback.
            steps.append(("Install Node.js dependencies", python_env_manager.install_node_dependencies))
        steps.extend(
            [
                ("Build framework assets", lambda: self._build_framework_assets(python_env_manager)),
                ("Configure Redis", self._configure_redis),
            ]
        )
        if self.bench.config.db_type == "mariadb" and self.bench.config.mariadb.existing:
            steps.append(("Configure external MariaDB", self._configure_existing_mariadb))
        # `pilot start` prepares the Admin frontend once a disabled Admin is enabled.
        if self.bench.config.admin.enabled:
            steps.append(("Prepare admin frontend", lambda: self._ensure_admin_frontend(on_progress)))
        steps.append(("Generate process config", self._generate_process_config))

        total = len(steps)
        for i, (description, action) in enumerate(steps, start=1):
            on_progress(f"[{i}/{total}] {description}...")
            action()

    def _rollback(self, on_progress: Callable[[str], None]) -> None:
        """Undo the recorded setup steps, newest first."""
        if not self._rollback_actions:
            return
        on_progress("\nRolling back changes...")
        for label, fn in reversed(self._rollback_actions):
            on_progress(f"  Removing {label}...")
            try:
                fn()
            except Exception as e:
                on_progress(f"    Warning: rollback step failed - {e}")
        on_progress("\nRollback complete. bench.toml is preserved - fix the issue and run init again.")

    def _remove_bench_dirs(self) -> None:
        """Remove the directories this setup created."""
        for name in self._created_directories:
            p = self.bench.path / name
            if p.exists() or p.is_symlink():
                shutil.rmtree(p, ignore_errors=True)

    def _create_bench_structure(self) -> None:
        """Create the bench directories that do not exist yet."""
        self._created_directories = [
            name
            for name in ("apps", "sites", "logs", "config", "pids", "env", "admin", OVERWRITE_JOURNAL)
            if not (self.bench.path / name).exists() and not (self.bench.path / name).is_symlink()
        ]
        self._rollback_actions.append(("bench directories", self._remove_bench_dirs))
        self.bench.create_directories()
        self.bench.write_common_site_config()
        with update_common_site_config(self.bench.sites_path) as config:
            config.setdefault("server_script_enabled", True)

    def _create_virtualenv(self, python_env_manager) -> None:
        """Install Python and create the virtual environment."""
        python_env_manager.ensure_python()
        python_env_manager.create_venv()

    def _install_framework_apps(self, python_env_manager, on_progress: Callable[[str], None]) -> None:
        """Clone or link the framework apps and install them into the environment."""
        for app in self.bench.init_apps():
            if app.config.is_linked:
                on_progress(f"  Linking {app.config.name} from {app.config.path}...")
                app.link()
            elif not app.is_cloned:
                on_progress(f"  Cloning {app.config.name}...")
                app.clone()
            if self.commit and app.config.name == self.bench.config.framework_app.name:
                on_progress(f"  Checking out {app.config.name} at {self.commit[:8]}...")
                app.checkout_commit(self.commit)
            on_progress(f"  Installing {app.config.name}...")
            python_env_manager.install_app(app)
        self.bench.write_apps_txt()

    def _build_framework_assets(self, python_env_manager) -> None:
        """Build the framework app's assets, or download its prebuilt archive."""
        from pilot.core.app import App

        python_env_manager.build_assets_for_app(
            App(self.bench.config.framework_app, self.bench), skip_frontend=self.skip_frontend
        )

    def _ensure_admin_password(self) -> None:
        """Generate and save an admin password when the Admin is on and has none."""
        import secrets

        admin = self.bench.config.admin
        if not admin.enabled or admin.password:
            return
        admin.set_password(secrets.token_urlsafe(12))
        self.bench.config.write(self.bench.path)

    def _ensure_database_credentials(self) -> None:
        """Generate a root password and free port for a fresh shared DB server,
        the first time any bench on this host provisions one. Later benches on
        the same host inherit them from common_config.toml instead."""
        if self.bench.config.db_type not in ("mariadb", "postgres"):
            return
        import secrets

        from pilot.internal.host_resources import LocalPort

        db = (
            self.bench.config.mariadb
            if self.bench.config.db_type == "mariadb"
            else self.bench.config.postgres
        )
        if db.existing or db.root_password:
            return
        db.port = LocalPort(db.port).get_first_free()
        db.root_password = secrets.token_hex(nbytes=8)
        self.bench.config.write(self.bench.path)

    def _configure_redis(self) -> None:
        """Write the Redis configs."""
        from pilot.managers.redis import RedisManager

        RedisManager(self.bench.config.redis, self.bench).generate_configs()

    def _generate_process_config(self) -> None:
        """Write the process manager config."""
        from pilot.managers.processes.local import ProcessManager

        ProcessManager.for_bench(self.bench).write_config()

    def _ensure_admin_frontend(self, on_progress: Callable[[str], None]) -> None:
        """Build the Admin frontend if it is missing."""
        from admin.backend.frontend import ensure_admin_frontend

        ensure_admin_frontend(on_progress)

    def _install_system_packages(self) -> None:
        """Install the system packages the bench needs."""
        from pilot.managers.environment import PythonEnvManager
        from pilot.managers.packages import get_package_manager
        from pilot.managers.redis import RedisManager

        pkg = get_package_manager()

        # Provision only the configured database engine.
        if self.bench.config.db_type == "postgres":
            self._provision_or_verify(self._postgres_manager(), "PostgreSQL")
        elif self.bench.config.db_type == "sqlite":
            pass
        else:
            self._provision_or_verify(self._mariadb_manager(), "MariaDB")

        RedisManager(self.bench.config.redis, self.bench).install()
        self._install_build_headers(pkg)
        PythonEnvManager(self.bench).ensure_python()

    def _provision_or_verify(self, manager, label: str) -> None:
        """Provision a new database server or check the credentials of an existing one."""
        if not manager.config.existing:
            manager.provision()
            return
        if not manager.has_valid_credentials():
            from pilot.exceptions import BenchError

            raise BenchError(
                f"Could not connect to existing {label} server at "
                f"{manager.config.host}:{manager.config.port} as '{manager.config.admin_user}'. "
                "Check the host, port, username, and password."
            )

    def _install_build_headers(self, pkg) -> None:
        """Install the build headers that Python packages need on Linux."""
        # frappe imports mysqlclient in its __init__.py for every engine, so the
        # MariaDB client headers are always required; postgres benches additionally
        # need libpq headers for psycopg. install.sh provisions them once for the
        # whole host, so pilot init only ever verifies them.
        from pilot.exceptions import BenchError
        from pilot.managers.platform import HostPlatform

        if not HostPlatform().is_linux:
            return
        postgres = self.bench.config.db_type == "postgres"
        packages = ["build-essential", "pkg-config", "git", "python3-dev", "libmariadb-dev"]
        if postgres:
            packages.append("libpq-dev")
        missing = [p for p in packages if not pkg.is_installed(p)]
        if missing:
            raise BenchError(
                f"Missing system packages: {', '.join(missing)}. Re-run install.sh "
                "as root to install them, or install them yourself."
            )

    def _postgres_manager(self):
        """The PostgreSQL manager for this bench."""
        from pilot.managers.database import PostgresManager

        return PostgresManager(self.bench.config.postgres)

    def _mariadb_manager(self):
        """The MariaDB manager for this bench."""
        from pilot.managers.database import MariaDBManager

        return MariaDBManager(self.bench.config.mariadb)

    def _configure_existing_mariadb(self) -> None:
        """Apply Frappe defaults and optional CI tuning on an external MariaDB server."""
        self._mariadb_manager().configure_existing_server(ephemeral=self.ephemeral_database)
