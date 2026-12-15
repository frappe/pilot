from __future__ import annotations

import json
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from pilot.exceptions import BenchError, CommandError, MigrateError
from pilot.internal.command import run_command

if TYPE_CHECKING:
    from pilot.core.site import Site


class SiteCommands:
    def __init__(self, site: "Site") -> None:
        self.site = site

    def set_admin_password(self, password: str) -> None:
        """Change Administrator credentials without putting the secret in argv."""
        if not isinstance(password, str) or not password.strip():
            raise BenchError("Site Administrator password must not be empty.")
        program = (
            "import json, sys, frappe\n"
            "from frappe.utils.password import update_password\n"
            "data = json.load(sys.stdin)\n"
            "frappe.init(site=data['site'], sites_path='.')\n"
            "try:\n"
            "    frappe.connect()\n"
            "    update_password('Administrator', data['password'], logout_all_sessions=True)\n"
            "    frappe.db.commit()\n"
            "finally:\n"
            "    frappe.destroy()\n"
        )
        run_command(
            [*self.site.bench.python_argv, "-c", program],
            cwd=self.site.bench.sites_path,
            stdin_text=json.dumps({"site": self.site.config.name, "password": password}),
            redactions=[password],
            timeout=120,
        )

    def rotate_encryption_key(self) -> None:
        """Give the site a new encryption key and re-encrypt its stored secrets with it.
        Signed links made with the old key stop working."""
        program = (
            "import sys, frappe\n"
            "from cryptography.fernet import Fernet\n"
            "from frappe.installer import update_site_config\n"
            "frappe.init(site=sys.stdin.read(), sites_path='.')\n"
            "try:\n"
            "    frappe.connect()\n"
            "    old_key = frappe.conf.get('encryption_key')\n"
            "    new_key = Fernet.generate_key().decode()\n"
            "    rows = frappe.db.sql('select doctype, name, fieldname, password from `__Auth`'\n"
            "        ' where encrypted = 1', as_dict=True)\n"
            "    if rows and not old_key:\n"
            "        raise RuntimeError('Encrypted values exist but the site has no encryption key.')\n"
            "    old, new = (Fernet(old_key.encode()) if old_key else None), Fernet(new_key.encode())\n"
            "    for row in rows:\n"
            "        value = new.encrypt(old.decrypt(row.password.encode())).decode()\n"
            "        frappe.db.sql('update `__Auth` set password = %s where doctype = %s'\n"
            "            ' and name = %s and fieldname = %s',\n"
            "            (value, row.doctype, row.name, row.fieldname))\n"
            "    update_site_config('encryption_key', new_key)\n"
            "    try:\n"
            "        frappe.db.commit()\n"
            "    except BaseException:\n"
            "        update_site_config('encryption_key', old_key)\n"
            "        raise\n"
            "finally:\n"
            "    frappe.destroy()\n"
        )
        run_command(
            [*self.site.bench.python_argv, "-c", program],
            cwd=self.site.bench.sites_path,
            stdin_text=self.site.config.name,
            timeout=120,
        )

    def create(self, db_type: str | None = None) -> None:
        """Create the site with bench new-site."""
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
        cmd += ["--admin-password", self.site.config.admin_password]
        cmd += self.db_args(engine)
        # frappe would name the database itself, at random; pilot names it so the setup
        # account can be granted that database and nothing else.
        database = f"_{secrets.token_hex(8)}" if engine == "mariadb" else ""
        if database:
            cmd += ["--db-name", database]
        with self.setup_credentials(engine, database) as credentials:
            run_command(cmd + credentials, cwd=self.site.bench.sites_path, stream_output=True)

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
        """Reinstall the site with a new admin password."""
        if not isinstance(admin_password, str) or not admin_password.strip():
            raise BenchError("Site Administrator password must not be empty.")
        cmd = self.site._frappe_call(
            "frappe",
            "--site",
            self.site.config.name,
            "reinstall",
            "--yes",
            "--admin-password",
            admin_password,
        )
        with self.setup_credentials(self.site.db_type) as credentials:
            run_command(cmd + credentials, cwd=self.site.bench.sites_path, stream_output=True)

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
            raise BenchError(f"Could not check the background jobs of {self.site.config.name}: {reason}") from error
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
