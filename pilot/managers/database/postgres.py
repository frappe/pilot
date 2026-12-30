from __future__ import annotations

import os
import re
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path

from pilot.config import PostgresConfig
from pilot.core.postgres_memory import calculate_postgres_memory
from pilot.exceptions import DatabaseError
from pilot.internal.atomic_file import atomic_write_private_text
from pilot.internal.command import run_command
from pilot.managers.database.base import UserOwnedDBManager
from pilot.managers.platform import HostPlatform


class PostgresManager(UserOwnedDBManager):
    """Manages the shared per-user PostgreSQL server."""

    client_timeout = 5
    debian_postgres_root = Path("/usr/lib/postgresql")

    _UNIT_NAME = "pilot-postgres.service"
    _DISPLAY_NAME = "PostgreSQL"
    _SYSTEM_PACKAGE = "postgresql"
    _BREW_FORMULA_BASE = "postgresql"
    _DEFAULT_VERSION = "16"
    # PostgreSQL never extends the timeout, and a crash recovery has no upper limit.
    _START_TIMEOUT = "infinity"
    config: PostgresConfig

    def __init__(self, config: PostgresConfig) -> None:
        self.config = config

    @property
    def state_dir(self) -> Path:
        """One rootless PostgreSQL server per host, shared by all its benches."""
        from pilot.core.server import Server

        return Server().root / "databases" / "postgres"

    @property
    def config_dir(self) -> Path:
        """The config directory."""
        return self.state_dir / "config"

    @property
    def data_dir(self) -> Path:
        """The data directory."""
        return self.state_dir / "data"

    @property
    def socket_dir(self) -> Path:
        """The socket directory."""
        # Postgres' compiled-in default (often /var/run/postgresql) is owned by
        # the 'postgres' OS user/group, not the bench user - pin a directory
        # we actually own so both the server and psql can use it.
        return self.state_dir / "run"

    @property
    def site_address(self) -> tuple[str, int]:
        """Where sites connect: the local PgBouncer once it is on and set up, else the server."""
        from pilot.managers.database.pgbouncer import PgBouncerManager

        pgbouncer = PgBouncerManager(self.config)
        if pgbouncer.is_enabled:
            return "127.0.0.1", pgbouncer.port
        return self.config.host, self.config.port

    def is_installed(self) -> bool:
        """Whether PostgreSQL is installed."""
        return bool(
            HostPlatform().get_executable_path("psql")
            or HostPlatform().get_executable_path("postgres")
            or HostPlatform().get_executable_path("initdb")
        )

    def is_provisioned(self) -> bool:
        """Whether the server is set up and secured."""
        if HostPlatform().is_macos:
            return self.is_running() and not self.is_unsecured()
        return super().is_provisioned() and self.postgresql_conf_path.exists()

    def is_unsecured(self) -> bool:
        """True when the admin role has no password in pg_authid."""
        role = self._sql_quote(self.config.admin_user)
        cmd = [
            self._psql() or "psql",
            "-p",
            str(self.config.port),
            "-d",
            "postgres",
            "-tAc",
            f"SELECT rolpassword IS NULL FROM pg_authid WHERE rolname = {role}",
        ]
        if not HostPlatform().is_macos:
            cmd[1:1] = ["-h", str(self.socket_dir)]
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.client_timeout,
            )
        except subprocess.TimeoutExpired:
            return False
        if result.returncode != 0:
            return False
        output = result.stdout.strip()
        # Empty output means the role doesn't exist yet at all - also fresh.
        return output in ("", "t")

    def provision(self) -> None:
        """Install, start and secure the shared PostgreSQL server."""
        self.install()
        if HostPlatform().is_macos:
            if not self.is_running():
                self.start()
        else:
            self._provision_user_owned()
        self._wait_until_reachable()
        self.secure()

    def _provision_user_owned(self) -> None:
        """Create, start and secure the user-owned server."""
        if not self.is_provisioned():
            self._ensure_port_available()
            self.data_dir.parent.mkdir(parents=True, exist_ok=True)
            self.socket_dir.mkdir(parents=True, exist_ok=True)
            # No --username: the bootstrap superuser is the bench OS user.
            # initdb's default lets every local user in without a password.
            run_command(
                [
                    self._server_binary("initdb"),
                    "-D",
                    str(self.data_dir),
                    "--auth-local=peer",
                    "--auth-host=scram-sha-256",
                ]
            )
            self._move_generated_config_into_config_dir()
            self.write_memory_sizing()
            self.include_memory_sizing()
            self._install_unit()
        self.enable_and_start()

    def _move_generated_config_into_config_dir(self) -> None:
        """initdb writes postgresql.conf/pg_hba.conf/pg_ident.conf into the data
        dir; move them into our own config/ dir. hba_file/ident_file default to
        the -D data directory regardless of --config-file, so point them at
        their new location explicitly from within postgresql.conf."""
        self.config_dir.mkdir(parents=True, exist_ok=True)
        for name in ("postgresql.conf", "pg_hba.conf", "pg_ident.conf"):
            (self.data_dir / name).replace(self.config_dir / name)
        postgresql_conf = self.postgresql_conf_path
        postgresql_conf.write_text(
            postgresql_conf.read_text()
            + f"\nhba_file = '{self.config_dir / 'pg_hba.conf'}'\n"
            + f"ident_file = '{self.config_dir / 'pg_ident.conf'}'\n"
        )

    @property
    def postgresql_conf_path(self) -> Path:
        """The main config file."""
        return self.config_dir / "postgresql.conf"

    @property
    def host_access_path(self) -> Path:
        """The file that says who may connect, and how."""
        return self.config_dir / "pg_hba.conf"

    @property
    def is_password_optional(self) -> bool:
        """Whether the server lets a local connection in without a password."""
        lines = self.host_access_path.read_text().splitlines()
        return any(re.match(r"(local|host\w*)\s.*\strust\b", line) for line in lines)

    def require_passwords(self) -> None:
        """Ask TCP connections for a password, and let the bench user in by name on the socket."""
        text = self.host_access_path.read_text()
        text = re.sub(r"(?m)^(local[ \t].*[ \t])trust\b", r"\1peer", text)
        text = re.sub(r"(?m)^(host\w*[ \t].*[ \t])trust\b", r"\1scram-sha-256", text)
        self.write_host_access(text)

    def write_host_access(self, text: str) -> None:
        """Save pg_hba.conf and let the running server read it. Open connections stay."""
        atomic_write_private_text(self.host_access_path, text)
        run_command([self._server_binary("pg_ctl"), "reload", "-D", str(self.data_dir)])
        # The server reads the file a moment after the signal.
        time.sleep(1)

    @property
    def memory_sizing_path(self) -> Path:
        """The settings Pilot sizes from host memory."""
        return self.config_dir / "pilot-memory.conf"

    @property
    def memory_mb(self) -> int:
        """The memory PostgreSQL is sized from: the host's, or a lower cgroup limit such as a container's."""
        total_memory_mb = self._total_memory_mb()
        return min(total_memory_mb, container_memory_limit_mb() or total_memory_mb)

    def write_memory_sizing(self) -> None:
        """Size shared_buffers, effective_cache_size and max_connections from host memory. The unit runs this
        before each start, so a resized host changes them."""
        sizing = calculate_postgres_memory(self.memory_mb)
        atomic_write_private_text(self.memory_sizing_path, sizing.config_text)

    @property
    def memory_sizing_include(self) -> str:
        """The postgresql.conf line that reads the sized settings."""
        return f"include_if_exists '{self.memory_sizing_path}'"

    @property
    def is_memory_sizing_included(self) -> bool:
        """Whether postgresql.conf reads the sized settings."""
        return self.memory_sizing_include in self.postgresql_conf_path.read_text().splitlines()

    def include_memory_sizing(self) -> None:
        """Include the sized settings last in postgresql.conf, so they win over its own lines.
        `ALTER SYSTEM` still wins over them."""
        if self.is_memory_sizing_included:
            return
        text = self.postgresql_conf_path.read_text().rstrip()
        atomic_write_private_text(self.postgresql_conf_path, f"{text}\n{self.memory_sizing_include}\n")

    @property
    def has_custom_memory_settings(self) -> bool:
        """Whether postgresql.conf sets a sized setting to other than initdb's value, or includes other files
        that could."""
        initdb_values = {"shared_buffers": "128mb", "max_connections": "100", "effective_cache_size": "4gb"}
        text = self.postgresql_conf_path.read_text().replace(self.memory_sizing_include, "")
        if re.search(r"^[ \t]*include", text, re.MULTILINE | re.IGNORECASE):
            return True
        found = re.findall(
            r"^[ \t]*(shared_buffers|max_connections|effective_cache_size)\b[ \t]*=?[ \t]*'?([^'\s#]+)",
            text,
            re.MULTILINE | re.IGNORECASE,
        )
        return any(value.lower() != initdb_values[name.lower()] for name, value in found)

    def _ensure_port_available(self) -> None:
        """Fail if an unowned process is already listening on the configured port."""
        try:
            with socket.create_connection(("127.0.0.1", self.config.port), timeout=0.3):
                pass
        except OSError:
            return  # nothing listening there - free to bind
        raise DatabaseError(
            f"Port {self.config.port} is already in use by another service "
            f"(e.g. a system-wide PostgreSQL). Free it, or set postgres.port in "
            f"bench.toml to an unused port, then retry."
        )

    @property
    def sizing_unit_path(self) -> Path:
        """The unit that sizes PostgreSQL before each start."""
        return self.user_unit_dir / "pilot-postgres-sizing.service"

    @property
    def sizing_unit_text(self) -> str:
        """`-P` keeps the working directory off the import path."""
        from pilot.core.server import Server

        root = str(Server().root).replace("%", "%%")
        python = shlex.quote(sys.executable).replace("%", "%%")
        return (
            "[Unit]\n"
            "Description=Size PostgreSQL from host memory\n"
            f"Before={self._UNIT_NAME}\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"WorkingDirectory={root}\n"
            f'Environment="PYTHONPATH={root}"\n'
            f"ExecStart={python} -P -m pilot.internal.postgres_startup\n"
        )

    @property
    def sizing_dependency(self) -> str:
        """PostgreSQL only wants the sizing unit: when it fails, PostgreSQL starts with its last settings."""
        return f"Wants={self.sizing_unit_path.name}\nAfter={self.sizing_unit_path.name}\n"

    def install_sizing_unit(self) -> None:
        """Size memory before each start of an existing server. Its own unit gets only the dependency, so it
        keeps its binary, port and edits."""
        unit = self.unit_path.read_text()
        if not unit.startswith("[Unit]\n"):
            raise DatabaseError(f"{self.unit_path} has no valid Unit section, so it is not sized at start.")
        atomic_write_private_text(self.sizing_unit_path, self.sizing_unit_text)
        if self.sizing_dependency not in unit:
            unit = unit.replace("[Unit]\n", f"[Unit]\n{self.sizing_dependency}", 1)
            atomic_write_private_text(self.unit_path, unit)
        run_command(self._systemctl("daemon-reload"), env=self._systemctl_env())

    def _install_unit(self) -> None:
        """Write the user systemd unit."""
        postgres = self._server_binary("postgres")
        content = (
            "[Unit]\n"
            f"{self.sizing_dependency}"
            "Description=PostgreSQL (pilot, user-owned)\n\n"
            "[Service]\n"
            f"{self.notify_service_lines}"
            f"ExecStart={postgres} -D {self.data_dir} "
            f"--config-file={self.postgresql_conf_path} -p {self.config.port} "
            f"-c listen_addresses=127.0.0.1 -c unix_socket_directories={self.socket_dir}\n"
            "Restart=on-failure\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )
        unit_dir = self.user_unit_dir
        unit_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_private_text(self.sizing_unit_path, self.sizing_unit_text)
        self.unit_path.write_text(content)
        run_command(self._systemctl("daemon-reload"), env=self._systemctl_env())

    def secure(self) -> None:
        """Create/update the admin role so Frappe can connect over TCP."""
        if not self.config.root_password:
            print(
                "  postgres.root_password is empty - skipping superuser setup. "
                "Set it in Settings before creating PostgreSQL sites."
            )
            return
        if self.has_valid_credentials():
            return
        self._run_sql_as_superuser(self._ensure_role_sql())
        if not self.has_valid_credentials():
            raise DatabaseError(
                f"PostgreSQL is installed but bench could not authenticate as '{self.config.admin_user}' "
                "over TCP. Ensure the server's pg_hba.conf allows password auth from localhost, or set "
                "postgres.root_password to the existing superuser password."
            )

    def has_valid_credentials(self, password: str | None = None) -> bool:
        """Check admin credentials using PGPASSWORD, never argv."""
        result = self._run_admin_query("SELECT 1", password)
        return result is not None and result.returncode == 0

    @property
    def max_connections(self) -> int:
        """The connection limit the server runs with."""
        result = self._run_admin_query("SHOW max_connections")
        if result is None or result.returncode != 0:
            reason = result.stderr.strip() if result else "psql is missing or the server did not answer"
            raise DatabaseError(f"Could not read max_connections from PostgreSQL: {reason}")
        return int(result.stdout.strip())

    def _run_admin_query(self, sql: str, password: str | None = None) -> subprocess.CompletedProcess | None:
        """Run one query as the admin user over TCP, or None when psql is missing or the server does not answer."""
        pw = self.config.root_password if password is None else password
        return self.has_valid_login(self.config.admin_user, pw, "postgres")

    def has_valid_login(self, user: str, password: str, database: str) -> bool:
        """Whether the server lets this user into the database over TCP, as Frappe connects."""
        psql = self._psql()
        if not psql:
            return None
        try:
            return subprocess.run(
                [
                    psql,
                    "-h",
                    self.config.host,
                    "-p",
                    str(self.config.port),
                    "-U",
                    user,
                    "-d",
                    database,
                    "-tAc",
                    sql,
                ],
                env={
                    **os.environ,
                    "PGPASSWORD": password,
                    "PGCONNECT_TIMEOUT": str(self.client_timeout),
                },
                capture_output=True,
                text=True,
                timeout=self.client_timeout,
            )
        except subprocess.TimeoutExpired:
            return None

    def _ensure_role_sql(self) -> str:
        """SQL that creates or updates the admin role."""
        role = self._quote_ident(self.config.admin_user)
        name = self._sql_quote(self.config.admin_user)
        pw = self._sql_quote(self.config.root_password)
        return (
            "DO $$ BEGIN "
            f"IF EXISTS (SELECT FROM pg_roles WHERE rolname = {name}) THEN "
            f"ALTER ROLE {role} WITH LOGIN SUPERUSER PASSWORD {pw}; "
            "ELSE "
            f"CREATE ROLE {role} WITH LOGIN SUPERUSER PASSWORD {pw}; "
            "END IF; END $$;"
        )

    def _run_sql_as_superuser(self, sql: str) -> None:
        """Run SQL as the database superuser."""
        # Peer/trust auth lets the bench OS user bootstrap without sudo.
        # Linux needs our socket_dir; Homebrew already uses a user-owned socket.
        cmd = [
            self._psql() or "psql",
            "-p",
            str(self.config.port),
            "-v",
            "ON_ERROR_STOP=1",
            "-d",
            "postgres",
        ]
        if not HostPlatform().is_macos:
            cmd[1:1] = ["-h", str(self.socket_dir)]
        subprocess.run(cmd, input=sql, text=True, check=True)

    def is_reachable(self) -> bool:
        """Whether the server accepts connections."""
        ready = HostPlatform().get_executable_path("pg_isready")
        if ready:
            result = subprocess.run(
                [ready, "-h", self.config.host, "-p", str(self.config.port)], capture_output=True
            )
            return result.returncode == 0
        return self.is_running()

    def _server_binary(self, name: str) -> str:
        """The path of a server binary; raise when it is missing."""
        found = HostPlatform().get_executable_path(name)
        if found:
            return found
        candidates = sorted(self.debian_postgres_root.glob(f"*/bin/{name}"), key=self._debian_version_key)
        if candidates:
            return str(candidates[-1])
        return name

    @staticmethod
    def _debian_version_key(binary: Path) -> tuple[int, ...]:
        """The version of a Debian PostgreSQL binary, for sorting."""
        version = binary.parent.parent.name
        return tuple(int(part) for part in version.split(".") if part.isdigit())

    def client_binary(self, name: str) -> str:
        """The path of a client binary, or its name."""
        return self._client_binary(name) or name

    def _psql(self) -> str | None:
        """The psql path, if found."""
        return self._client_binary("psql")

    def _client_binary(self, name: str) -> str | None:
        """The path of a client binary, if found."""
        found = HostPlatform().get_executable_path(name)
        if found:
            return found
        if HostPlatform().is_macos:
            result = subprocess.run(
                ["brew", "--prefix", self._brew_package()], capture_output=True, text=True
            )
            if result.returncode == 0:
                candidate = Path(result.stdout.strip()) / "bin" / name
                if candidate.exists():
                    return str(candidate)
        return None

    @staticmethod
    def _sql_quote(value: str) -> str:
        """Quote a value as a PostgreSQL string literal."""
        return "'" + value.replace("'", "''") + "'"

    @staticmethod
    def _quote_ident(value: str) -> str:
        """Quote an identifier (role name)."""
        return '"' + value.replace('"', '""') + '"'


CGROUP_ROOT = Path("/sys/fs/cgroup")
PROCESS_CGROUP = Path("/proc/self/cgroup")


def container_memory_limit_mb() -> int | None:
    """The lowest cgroup v2 memory limit on the user manager the databases run under and the groups above it,
    such as a container's, or None without one. A limit on one unit below the manager caps only that unit."""
    limits = [limit for group in user_manager_cgroups() if (limit := cgroup_memory_max_mb(group))]
    return min(limits, default=None)


def user_manager_cgroups() -> list[Path]:
    """This process's user manager cgroup, or its own cgroup without one, and every cgroup above it."""
    try:
        entry = next(line for line in PROCESS_CGROUP.read_text().splitlines() if line.startswith("0::"))
    except (OSError, StopIteration):
        return [CGROUP_ROOT]
    parts = [part for part in entry[3:].split("/") if part]
    manager = next((index for index, part in enumerate(parts) if part.startswith("user@")), len(parts) - 1)
    group = CGROUP_ROOT.joinpath(*parts[: manager + 1])
    return [group, *(parent for parent in group.parents if parent.is_relative_to(CGROUP_ROOT))]


def cgroup_memory_max_mb(group: Path) -> int | None:
    """The cgroup's memory.max in MB, or None when it has none."""
    try:
        limit = (group / "memory.max").read_text().strip()
    except OSError:
        return None
    return int(limit) // (1024 * 1024) if limit.isdigit() else None
