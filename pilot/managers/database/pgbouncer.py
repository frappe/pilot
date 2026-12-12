from __future__ import annotations

import os
import re
import socket
import subprocess
from pathlib import Path

from pilot.config import PostgresConfig
from pilot.exceptions import DatabaseError
from pilot.internal.atomic_file import atomic_write_private_text
from pilot.internal.command import run_command
from pilot.internal.private_files import PrivateDirectory
from pilot.managers.database.base import UserOwnedDBManager
from pilot.managers.platform import HostPlatform


class PgBouncerManager(UserOwnedDBManager):
    """Manages the shared per-user PgBouncer in front of PostgreSQL.

    Session pooling keeps server connections open between Frappe requests, so a request skips
    PostgreSQL's per-connection process start. Every site role logs in through `auth_query`,
    so no site password is copied here."""

    _UNIT_NAME = "pilot-pgbouncer.service"
    _DISPLAY_NAME = "PgBouncer"
    _SYSTEM_PACKAGE = "pgbouncer"
    RESERVED_CONNECTIONS = 20
    MINIMUM_POOL_SIZE = 2
    AUTH_POOL_SIZE = 2
    MINIMUM_VERSION = (1, 19)
    config: PostgresConfig

    def __init__(self, config: PostgresConfig) -> None:
        self.config = config

    @property
    def state_dir(self) -> Path:
        """One PgBouncer per host, shared by all its benches."""
        from pilot.core.server import Server

        return Server().root / "databases" / "pgbouncer"

    @property
    def config_path(self) -> Path:
        """The pgbouncer.ini file."""
        return self.state_dir / "pgbouncer.ini"

    @property
    def auth_file_path(self) -> Path:
        """The file with the password of the user that runs `auth_query`."""
        return self.state_dir / "userlist.txt"

    @property
    def is_enabled(self) -> bool:
        """Whether sites should connect through PgBouncer: it is turned on and has been set up."""
        return self.config.pgbouncer and self.is_provisioned()

    @property
    def listen_port(self) -> int | None:
        """The port the written config listens on, or None before the first setup."""
        if not self.config_path.exists():
            return None
        found = re.search(r"^listen_port = (\d+)$", self.config_path.read_text(), re.MULTILINE)
        return int(found.group(1)) if found else None

    @property
    def has_port_change(self) -> bool:
        """Whether `postgres.pgbouncer_port` differs from the port PgBouncer listens on. Only
        `pilot setup production` moves PgBouncer, since it also moves the sites."""
        return self.listen_port is not None and self.listen_port != self.config.pgbouncer_port

    def is_installed(self) -> bool:
        """Whether PgBouncer is installed."""
        return bool(HostPlatform().get_executable_path("pgbouncer"))

    @property
    def has_new_port(self) -> bool:
        """Whether setup will listen on a port PgBouncer does not listen on yet, as on its first setup."""
        return self.listen_port != self.config.pgbouncer_port

    @property
    def previous_ports_path(self) -> Path:
        """The ports PgBouncer left whose sites setup has not moved yet."""
        return self.state_dir / "previous-ports"

    @property
    def ports(self) -> set[int]:
        """Every port a site may reach PgBouncer on: the current one and the ones it left."""
        path = self.previous_ports_path
        previous = {int(port) for port in path.read_text().split()} if path.exists() else set()
        return previous | ({self.listen_port} if self.listen_port is not None else set())

    def forget_previous_ports(self) -> None:
        """Forget the ports PgBouncer left, once setup has moved their sites."""
        self.previous_ports_path.unlink(missing_ok=True)

    @property
    def port(self) -> int:
        """The port PgBouncer listens on: the written one, or the configured one before the first setup."""
        return self.config.pgbouncer_port if self.listen_port is None else self.listen_port

    def is_reachable(self) -> bool:
        """Whether PgBouncer accepts connections."""
        return self.is_port_in_use(self.port)

    @staticmethod
    def is_port_in_use(port: int) -> bool:
        """Whether something on this host accepts connections on the port."""
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1):
                return True
        except OSError:
            return False

    def is_login_accepted(self, user: str, password: str, database: str) -> bool:
        """Whether PgBouncer logs this role in to its database, which runs `auth_query` and reaches the server."""
        from pilot.managers.database.postgres import PostgresManager

        psql = PostgresManager(self.config).client_binary("psql")
        command = [psql, "-h", "127.0.0.1", "-p", str(self.port), "-U", user, "-d", database]
        environment = {**os.environ, "PGPASSWORD": password, "PGCONNECT_TIMEOUT": "5"}
        try:
            result = subprocess.run(
                [*command, "-tAc", "SELECT 1"], env=environment, capture_output=True, timeout=10
            )
        except subprocess.TimeoutExpired:
            return False
        return result.returncode == 0

    def get_pool_size(self, site_count: int) -> int:
        """Each site's share of the connections PostgreSQL allows, keeping some for admin work and backups.
        Below the floor, many sites can again ask for more than the server allows."""
        from pilot.managers.database.postgres import PostgresManager

        budget = PostgresManager(self.config).max_connections - self.RESERVED_CONNECTIONS
        return max(self.MINIMUM_POOL_SIZE, budget // max(site_count, 1))

    def provision(self, pool_size: int) -> None:
        """Set up and start PgBouncer. A first setup that fails removes the unit again, so `is_enabled` stays
        false and no site or web unit points at a PgBouncer that never ran."""
        was_provisioned = self.is_provisioned()
        try:
            self.write_and_start(pool_size)
        except Exception:
            if not was_provisioned and self.is_provisioned():
                self.deprovision()
            raise

    def write_and_start(self, pool_size: int) -> None:
        """Write the config and unit, then start PgBouncer. A new port or unit restarts it. Otherwise it reloads,
        which keeps open connections and also applies a change whose earlier reload failed."""
        is_moving = self.has_new_port
        self.check_can_run()
        PrivateDirectory(self.state_dir).create(parents=True)
        if is_moving and self.listen_port is not None:
            atomic_write_private_text(
                self.previous_ports_path, "".join(f"{port}\n" for port in sorted(self.ports))
            )
        is_unit_changed = self._write(self.unit_path, self.unit_text)
        self._write(self.auth_file_path, self.auth_file_text)
        self._write(self.config_path, self.get_config_text(pool_size))
        if is_unit_changed:
            run_command(self._systemctl("daemon-reload"), env=self._systemctl_env())
        if self.is_running() and (is_unit_changed or is_moving):
            self.restart()
        elif self.is_running():
            self._control("reload")
        self.enable_and_start()
        self._wait_until_reachable()

    def deprovision(self) -> None:
        """Stop and disable PgBouncer and remove its unit, so `is_enabled` is false. Its config stays for a
        later setup."""
        run_command(self._systemctl("disable", "--now", self._UNIT_NAME), env=self._systemctl_env())
        self.unit_path.unlink()
        run_command(self._systemctl("daemon-reload"), env=self._systemctl_env())

    def check_can_run(self) -> None:
        """Fail before writing anything when PgBouncer cannot run here."""
        if HostPlatform().is_macos:
            raise DatabaseError("PgBouncer runs only on Linux. Set postgres.pgbouncer to false.")
        if not self.config.root_password:
            raise DatabaseError("PgBouncer needs postgres.root_password to look up site passwords.")
        if self.has_new_port and self.is_port_in_use(self.config.pgbouncer_port):
            raise DatabaseError(
                f"Port {self.config.pgbouncer_port} is in use. Set postgres.pgbouncer_port to a free port."
            )
        self.install()
        self._ensure_supported_version()

    def _ensure_supported_version(self) -> None:
        """An older PgBouncer has no `auth_dbname`, so `auth_query` would run as the admin user inside each
        site's database, where the site role controls `search_path`."""
        if self.version < self.MINIMUM_VERSION:
            installed = ".".join(map(str, self.version))
            raise DatabaseError(
                f"PgBouncer {installed} is too old; Pilot needs 1.19 or newer. Set postgres.pgbouncer to false."
            )

    def get_config_text(self, pool_size: int) -> str:
        """pgbouncer.ini: every database goes to the PostgreSQL server. PgBouncer before 1.21 finds the
        `auth_dbname` database only by name, not through `*`. Its pool only looks up passwords, so it stays small
        and inside the reserved connections."""
        server = f"host={self.server_host} port={self.config.port}"
        return (
            "[databases]\n"
            f"postgres = {server} pool_size={self.AUTH_POOL_SIZE}\n"
            f"* = {server}\n\n"
            "[pgbouncer]\n"
            "listen_addr = 127.0.0.1\n"
            f"listen_port = {self.config.pgbouncer_port}\n"
            "unix_socket_dir =\n"
            "auth_type = md5\n"
            f"auth_file = {self.auth_file_path}\n"
            f"auth_user = {self.config.admin_user}\n"
            "auth_query = SELECT rolname, CASE WHEN rolvaliduntil < now() THEN NULL ELSE rolpassword END "
            "FROM pg_catalog.pg_authid WHERE rolname = $1 AND rolcanlogin\n"
            "auth_dbname = postgres\n"
            "pool_mode = session\n"
            "max_client_conn = 1000\n"
            f"default_pool_size = {pool_size}\n"
            "server_idle_timeout = 10\n"
            "server_login_retry = 1\n"
        )

    @property
    def version(self) -> tuple[int, ...]:
        """The installed PgBouncer version, such as (1, 22, 0)."""
        result = subprocess.run([self.server_binary, "--version"], capture_output=True, text=True, timeout=10)
        found = re.search(r"PgBouncer (\d+)\.(\d+)(?:\.(\d+))?", result.stdout)
        if not found:
            raise DatabaseError(f"Could not read the PgBouncer version: {result.stdout or result.stderr}")
        return tuple(int(part) for part in found.groups() if part is not None)

    @property
    def server_host(self) -> str:
        """Pilot's PostgreSQL listens on IPv4 only, and PgBouncer would also try `localhost`'s IPv6 address."""
        return "127.0.0.1" if self.config.host == "localhost" else self.config.host

    @property
    def auth_file_text(self) -> str:
        """The userlist line for the admin user."""
        user = self.config.admin_user.replace('"', '""')
        password = self.config.root_password.replace('"', '""')
        return f'"{user}" "{password}"\n'

    @property
    def unit_text(self) -> str:
        """The user systemd unit."""
        return (
            "[Unit]\n"
            "Description=PgBouncer (pilot, user-owned)\n"
            f"{self.postgres_dependency}\n"
            "[Service]\n"
            f"ExecStart={self.server_binary} {self.config_path}\n"
            "ExecReload=/bin/kill -HUP $MAINPID\n"
            f"KillSignal={self.stop_signal}\n"
            "TimeoutStopSec=15\n"
            "LimitNOFILE=4096\n"
            "Restart=on-failure\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )

    @property
    def stop_signal(self) -> str:
        """The signal that stops PgBouncer without waiting for its clients. PgBouncer 1.23 made SIGTERM wait
        for every client to disconnect, and SIGQUIT took over the fast shutdown."""
        return "SIGQUIT" if self.version >= (1, 23) else "SIGTERM"

    @property
    def postgres_dependency(self) -> str:
        """Pilot's own PostgreSQL starts first; an existing server is not a unit here."""
        if self.config.existing:
            return ""
        return "Requires=pilot-postgres.service\nAfter=pilot-postgres.service\n"

    @property
    def server_binary(self) -> str:
        """The pgbouncer path."""
        return HostPlatform().get_executable_path("pgbouncer") or "pgbouncer"

    @staticmethod
    def _write(path: Path, text: str) -> bool:
        """Write a private file; return whether it changed."""
        if path.exists() and path.read_text() == text:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_private_text(path, text)
        return True
