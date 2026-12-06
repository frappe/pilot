from __future__ import annotations

import socket
from pathlib import Path

from pilot.config import PostgresConfig
from pilot.exceptions import DatabaseError
from pilot.internal.command import run_command
from pilot.internal.private_files import PrivateDirectory, PrivateFile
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

    def is_installed(self) -> bool:
        """Whether PgBouncer is installed."""
        return bool(HostPlatform().get_executable_path("pgbouncer"))

    def is_reachable(self) -> bool:
        """Whether PgBouncer accepts connections."""
        try:
            with socket.create_connection(("127.0.0.1", self.config.pgbouncer_port), timeout=1):
                return True
        except OSError:
            return False

    def provision(self) -> None:
        """Write the config and unit, then start PgBouncer. A changed config restarts it."""
        if HostPlatform().is_macos:
            raise DatabaseError("PgBouncer runs only on Linux. Set postgres.pgbouncer to false.")
        if not self.config.root_password:
            raise DatabaseError("PgBouncer needs postgres.root_password to look up site passwords.")
        self.install()
        PrivateDirectory(self.state_dir).create(parents=True)
        changed = self._write(self.auth_file_path, self.auth_file_text)
        changed = self._write(self.config_path, self.config_text) or changed
        changed = self._write(self.unit_path, self.unit_text) or changed
        if changed:
            run_command(self._systemctl("daemon-reload"), env=self._systemctl_env())
            if self.is_running():
                self.restart()
        self.enable_and_start()
        self._wait_until_reachable()

    @property
    def config_text(self) -> str:
        """pgbouncer.ini: every database goes to the PostgreSQL server."""
        return (
            "[databases]\n"
            f"* = host={self.config.host} port={self.config.port}\n\n"
            "[pgbouncer]\n"
            "listen_addr = 127.0.0.1\n"
            f"listen_port = {self.config.pgbouncer_port}\n"
            "unix_socket_dir =\n"
            "auth_type = scram-sha-256\n"
            f"auth_file = {self.auth_file_path}\n"
            f"auth_user = {self.config.admin_user}\n"
            "auth_query = SELECT usename, passwd FROM pg_shadow WHERE usename = $1\n"
            "pool_mode = session\n"
            "max_client_conn = 1000\n"
            "default_pool_size = 20\n"
            "server_idle_timeout = 60\n"
        )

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
            "After=pilot-postgres.service\n\n"
            "[Service]\n"
            f"ExecStart={self.server_binary} {self.config_path}\n"
            "ExecReload=/bin/kill -HUP $MAINPID\n"
            "LimitNOFILE=4096\n"
            "Restart=on-failure\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )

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
        PrivateFile(path).write_text(text)
        return True
