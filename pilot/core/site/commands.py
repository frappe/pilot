from __future__ import annotations

import json
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.exceptions import BenchError, CommandError, MigrateError
from pilot.internal.command import run_command

if TYPE_CHECKING:
    from pilot.core.site import Site

FRAPPE_SCRIPTS = Path(__file__).parent / "frappe_scripts"


class SiteCommands:
    def __init__(self, site: "Site") -> None:
        self.site = site

    def run_frappe_script(
        self, name: str, payload: dict, redactions: list[str] | None = None, timeout: int = 120
    ) -> None:
        """Run `frappe_scripts/<name>.py` in the bench's Python, with the site and `payload` as JSON
        on stdin. The text goes by -c because the sandboxed bench Python runs only -c or -m."""
        run_command(
            [*self.site.bench.python_argv, "-c", (FRAPPE_SCRIPTS / f"{name}.py").read_text()],
            cwd=self.site.bench.sites_path,
            stdin_text=json.dumps({"site": self.site.config.name, **payload}),
            redactions=redactions,
            timeout=timeout,
        )

    def set_admin_password(self, password: str) -> None:
        """Change Administrator credentials without putting the secret in argv."""
        if not isinstance(password, str) or not password.strip():
            raise BenchError("Site Administrator password must not be empty.")
        self.run_frappe_script("set_admin_password", {"password": password}, redactions=[password])

    def create(self, db_type: str | None = None) -> None:
        """Create the site with bench new-site. Frappe takes the Administrator password from argv, so it
        gets a throwaway one, and the real one follows on stdin."""
        if (
            not isinstance(self.site.config.admin_password, str)
            or not self.site.config.admin_password.strip()
        ):
            raise BenchError("Site Administrator password must not be empty.")
        engine = db_type or self.site.bench.config.db_type
        cmd = self.site._frappe_call(
            "frappe",
            "--site",
            self.site.config.name,
            "new-site",
            self.site.config.name,
        )
        cmd += ["--admin-password", secrets.token_urlsafe(24)]
        cmd += self.db_args(engine)
        # frappe would name the database itself, at random; pilot names it so the setup
        # account can be granted that database and nothing else.
        database = f"_{secrets.token_hex(8)}" if engine == "mariadb" else ""
        if database:
            cmd += ["--db-name", database]
        with self.setup_credentials(engine, database) as credentials:
            run_command(cmd + credentials, cwd=self.site.bench.sites_path, stream_output=True)
        self.set_admin_password(self.site.config.admin_password)

    def restore(
        self,
        db_file: str,
        public_files: str | None = None,
        private_files: str | None = None,
    ) -> None:
        """Restore the site from a database file and file archives."""
        for directory in ("logs", "locks"):
            (self.site.path / directory).mkdir(exist_ok=True)
        cmd = self.site._frappe_call("frappe", "--site", self.site.config.name, "restore", db_file)
        if public_files:
            cmd += ["--with-public-files", public_files]
        if private_files:
            cmd += ["--with-private-files", private_files]
        with self.setup_credentials(self.site.db_type) as credentials:
            run_command(cmd + credentials, cwd=self.site.bench.sites_path, stream_output=True)

    def reinstall(self, admin_password: str) -> None:
        """Reinstall the site with a new admin password, set as create() does."""
        if not isinstance(admin_password, str) or not admin_password.strip():
            raise BenchError("Site Administrator password must not be empty.")
        cmd = self.site._frappe_call(
            "frappe",
            "--site",
            self.site.config.name,
            "reinstall",
            "--yes",
            "--admin-password",
            secrets.token_urlsafe(24),
        )
        with self.setup_credentials(self.site.db_type) as credentials:
            run_command(cmd + credentials, cwd=self.site.bench.sites_path, stream_output=True)
        self.set_admin_password(admin_password)

    def migrate(self, skip_failing: bool) -> str:
        """Run migration, streaming output live and returning the full captured output."""
        cmd = self.site._frappe_call("frappe", "--site", self.site.config.name, "migrate")
        if skip_failing:
            cmd.append("--skip-failing")
        result = run_command(cmd, cwd=self.site.bench.sites_path, tee_output=True)
        if result.returncode != 0:
            raise MigrateError(
                f"Migration failed for {self.site.config.name}",
                output=result.stdout,
                returncode=result.returncode,
            )
        return result.stdout

    def has_pending_background_jobs(self) -> bool:
        """Frappe's `ready-for-migration`: whether the site has a queued or running job."""
        cmd = self.site._frappe_call("frappe", "--site", self.site.config.name, "ready-for-migration")
        try:
            run_command(cmd, cwd=self.site.bench.sites_path, timeout=120)
        except CommandError as error:
            if "NOT READY for migration" in str(error):
                return True
            reason = str(error).strip().splitlines()[-1]
            raise BenchError(
                f"Could not check the background jobs of {self.site.config.name}: {reason}"
            ) from error
        return False

    def clear_cache(self) -> None:
        """Clear the site cache."""
        cmd = self.site._frappe_call("frappe", "--site", self.site.config.name, "clear-cache")
        result = run_command(cmd, cwd=self.site.bench.sites_path, stream_output=True)
        if result.returncode != 0:
            raise BenchError(f"Failed to clear cache for {self.site.config.name}")

    def enable_scheduler(self) -> None:
        """Turn on the site scheduler."""
        cmd = self.site._frappe_call("frappe", "--site", self.site.config.name, "enable-scheduler")
        result = run_command(cmd, cwd=self.site.bench.sites_path, stream_output=True)
        if result.returncode != 0:
            raise BenchError(f"Failed to enable the scheduler for {self.site.config.name}")

    @contextmanager
    def setup_credentials(self, db_type: str, database: str = "") -> Iterator[list[str]]:
        """Database credential arguments for one frappe setup command.

        MariaDB gets a throwaway account scoped to that site's database, dropped as soon
        as the command returns: frappe reads the credential from argv, where every local
        process can see it, and the admin password is far too valuable for that.
        """
        if db_type in ("postgres", "sqlite"):
            yield self.site.bench.get_db_root_args(db_type)
            return
        from pilot.core.database import site_database_name
        from pilot.managers.database import MariaDBManager

        if not database:
            try:
                database = site_database_name(self.site.bench.path, self.site.config.name)
            except FileNotFoundError:
                database = ""
        if not database:
            raise BenchError(
                f"Cannot determine the database for site '{self.site.config.name}'; refusing to "
                "run frappe with the root database password on the command line."
            )
        manager = MariaDBManager(self.site.bench.config.mariadb)
        with manager.temporary_setup_user(database) as (user, password):
            yield ["--db-root-username", user, "--db-root-password", password]

    def db_args(self, db_type: str) -> list[str]:
        """How to reach the server. Credentials come from setup_credentials."""
        if db_type == "postgres":
            return self.postgres_db_args()
        if db_type == "sqlite":
            return ["--db-type", "sqlite"]

        from pilot.managers.database import MariaDBManager

        # TCP, not the socket: the sandbox hides the socket, whose unix_socket login needs no password.
        mariadb = MariaDBManager(self.site.bench.config.mariadb)
        return ["--db-host", mariadb.site_host, "--db-port", str(mariadb.config.port)]

    def postgres_db_args(self) -> list[str]:
        """The new-site arguments for the PostgreSQL connection."""
        postgres = self.site.bench.config.postgres
        return [
            "--db-type",
            "postgres",
            "--db-host",
            postgres.host,
            "--db-port",
            str(postgres.port),
        ]
