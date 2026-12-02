import configparser
import logging
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from io import BufferedIOBase
from pathlib import Path
from typing import NoReturn

from pilot.config import MariaDBConfig
from pilot.core.database.engines.helpers import is_local_host
from pilot.core.database.mariadb_variables import (
    GENERIC_EDITABLE_MARIADB_VARIABLE_NAMES,
    MARIADB_VARIABLE_NAMES,
    MariaDBValue,
    MariaDBVariableValidator,
    mariadb_variable_spec,
)
from pilot.core.mariadb_memory import (
    MariaDBMemorySizing,
    MariaDBVariableLimits,
    calculate_mariadb_memory,
    calculate_mariadb_variable_limits,
    live_sizing_values,
    memory_high_for,
)
from pilot.exceptions import DatabaseError
from pilot.internal.atomic_file import (
    atomic_write_private_text,
    exclusive_file_lock,
)
from pilot.internal.command import run_command
from pilot.managers.database.base import UserOwnedDBManager
from pilot.managers.database.memory import MariaDBMemory
from pilot.managers.platform import HostPlatform


class _ManagedCnfParser(configparser.ConfigParser):
    def optionxform(self, optionstr: str) -> str:
        """Keep option names as written."""
        return optionstr


class MariaDBManager(UserOwnedDBManager):
    client_timeout = 5
    # A DDL batch on a loaded host can run far longer than it takes to connect.
    admin_sql_timeout = 600
    mebibyte = 1024 * 1024

    sized_for = re.compile(r"^# pilot-sized-for-memory-mb = (\d+)$", re.M)
    global_integer_variables = frozenset(
        {
            "innodb_buffer_pool_size",
            "innodb_buffer_pool_size_max",
            "max_connections",
        }
    )

    _UNIT_NAME = "pilot-mariadb.service"
    _DISPLAY_NAME = "MariaDB"
    _SYSTEM_PACKAGE = "mariadb-server"
    _BREW_FORMULA_BASE = "mariadb"
    _DEFAULT_VERSION = "11.8"
    # The value in MariaDB's own unit. mariadbd extends it while it recovers from a crash.
    _START_TIMEOUT = "15min"
    not_installed_hint = (
        " To use a database VM instead, run `pilot set-bench-config mariadb_unassigned true` before "
        "`pilot init`, then attach the VM with `pilot setup remote-database`."
    )
    config: MariaDBConfig

    def __init__(self, config: MariaDBConfig) -> None:
        self.config = config

    @classmethod
    def for_config(cls, config: MariaDBConfig) -> "MariaDBManager":
        """The manager for where the configured server runs."""
        if config.remote:
            from pilot.managers.database.remote_mariadb import RemoteMariaDBManager

            return RemoteMariaDBManager(config)
        if config.dedicated:
            from pilot.managers.database.dedicated_mariadb import DedicatedMariaDBManager

            return DedicatedMariaDBManager(config)
        if config.unassigned:
            from pilot.managers.database.unassigned_mariadb import UnassignedMariaDBManager

            return UnassignedMariaDBManager(config)
        return cls(config)

    @property
    def is_on_another_host(self) -> bool:
        """Whether this host has no Pilot-owned unit or files for the server: it runs on another host, or this
        host waits for one."""
        return self.config.existing or self.config.remote or self.config.unassigned

    @property
    def memory(self) -> MariaDBMemory:
        """The MariaDB memory sizing."""
        return MariaDBMemory(self)

    @property
    def state_dir(self) -> Path:
        """One rootless MariaDB server per host, shared by all its benches."""
        from pilot.core.server import Server

        return Server().root / "databases" / "mariadb"

    @property
    def config_dir(self) -> Path:
        """The config directory."""
        return self.state_dir / "config"

    @property
    def my_cnf_path(self) -> Path:
        """The main my.cnf."""
        return self.config_dir / "my.cnf"

    @property
    def managed_cnf_path(self) -> Path:
        """The config file Pilot edits."""
        return self.config_dir / "managed.cnf"

    @property
    def action_lock_path(self) -> Path:
        """The lock file for database actions."""
        return self.config_dir / "database-action"

    @property
    def data_dir(self) -> Path:
        """The data directory."""
        return self.state_dir / "data"

    @property
    def run_dir(self) -> Path:
        """The runtime directory."""
        return self.state_dir / "run"

    @property
    def pid_file(self) -> Path:
        """The server PID file."""
        return self.run_dir / "mysqld.pid"

    @property
    def error_log_path(self) -> Path:
        """In system/logs so the host's logrotate rule covers it. Deadlocks are read from here."""
        from pilot.core.server import Server

        return Server().root / "system" / "logs" / "mariadb-error.log"

    @property
    def slow_log_path(self) -> Path:
        """The slow query log."""
        from pilot.core.server import Server

        return Server().root / "system" / "logs" / "mariadb-slow.log"

    @property
    def socket_path(self) -> str:
        """The server socket."""
        if self.config.socket_path:
            return self.config.socket_path
        return str(self.run_dir / "mysqld.sock")

    def is_installed(self) -> bool:
        """Whether the MariaDB server is installed."""
        # HostPlatform().get_executable_path() searches sbin too; mysqld/mariadbd live in /usr/sbin.
        return bool(
            HostPlatform().get_executable_path("mysqld") or HostPlatform().get_executable_path("mariadbd")
        )

    def is_provisioned(self) -> bool:
        """Whether the server is set up and secured."""
        if HostPlatform().is_macos:
            return self.is_running() and not self.is_unsecured()
        return super().is_provisioned() and self.my_cnf_path.exists()

    def _provision_macos(self):
        """Start and secure the Homebrew server."""
        if not self.is_running():
            self.start()
        self._wait_until_reachable()
        self.secure_installation()

    def provision(self) -> None:
        """Install, start and secure the shared MariaDB server."""
        self.install()
        if HostPlatform().is_macos:
            return self._provision_macos()

        # Benches initialised in parallel share this server; one of them creates the data directory.
        self.config_dir.mkdir(parents=True, exist_ok=True)
        with exclusive_file_lock(self.config_dir / "provision"):
            if not self.is_provisioned():
                sizing = self._write_config()
                self._initialize_data_dir()
                self._install_unit(sizing)
        self.install_sizing_unit()
        self.enable_and_start()
        self._wait_until_reachable()
        self.secure_installation()
        return None

    def remove_local_server(self, keep_data: bool = False) -> None:
        """Stop Pilot's own server on this host and delete its units, after the host moved away from it.
        Its option files and data stay in `state_dir` with `keep_data`, so the host can go back to it.
        Raise before anything is deleted when the server does not stop."""
        if HostPlatform().is_macos:
            # Homebrew's server is not Pilot's to remove.
            return
        env = self._systemctl_env()
        sizing_unit = self.user_unit_dir / "pilot-mariadb-sizing.service"
        # A unit that was never installed makes systemctl fail, and there is nothing to stop. One call for
        # each unit, so a missing one does not keep the other running.
        for unit in (self._UNIT_NAME, sizing_unit.name):
            subprocess.run(
                self._systemctl("disable", "--now", unit),
                env=env,
                capture_output=True,
                timeout=self.admin_sql_timeout,
            )
        if self.is_running():
            raise DatabaseError(
                "Pilot's local MariaDB server did not stop, so its units and data are left in place. "
                f"Stop {self._UNIT_NAME}, then remove them by hand."
            )
        self.unit_path.unlink(missing_ok=True)
        sizing_unit.unlink(missing_ok=True)
        shutil.rmtree(self.memory.limits_path.parent, ignore_errors=True)
        run_command(self._systemctl("daemon-reload"), env=env)
        if not keep_data:
            shutil.rmtree(self.state_dir, ignore_errors=True)

    def _initialize_data_dir(self) -> None:
        """Create the data directory with mariadb-install-db."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        run_command(
            [
                "mariadb-install-db",
                f"--defaults-file={self.my_cnf_path}",
                f"--datadir={self.data_dir}",
                "--skip-test-db",
            ]
        )

    def _write_config(self) -> MariaDBMemorySizing:
        """Write every server setting into our own my.cnf so mariadbd, launched
        with --defaults-file, never falls back to reading /etc/mysql/my.cnf."""
        total_memory_mb = self._total_memory_mb()
        sizing = calculate_mariadb_memory(total_memory_mb, self.memory_share)
        limits = calculate_mariadb_variable_limits(total_memory_mb, self.memory_share)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.error_log_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_managed_cnf()
        content = (
            "# Managed by Pilot.\n"
            f"# pilot-sized-for-memory-mb = {total_memory_mb}\n"
            "[mysqld]\n"
            f"datadir = {self.data_dir}\n"
            f"socket = {self.socket_path}\n"
            f"port = {self.config.port}\n"
            f"pid-file = {self.pid_file}\n"
            f"log-error = {self.error_log_path}\n"
            "slow-query-log = ON\n"
            f"slow-query-log-file = {self.slow_log_path}\n"
            "long-query-time = 1\n"
            "log-output = FILE\n"
            f"{self.listen_options}"
            "\n"
            f"{self._render_tuning_options(sizing, limits)}"
            "\n"
            "[client]\n"
            f"socket = {self.socket_path}\n"
            f"port = {self.config.port}\n"
            "default-character-set = utf8mb4\n"
            "\n"
            "[mariadb-dump]\n"
            "max-allowed-packet = 512M\n"
            "\n"
            f"{self._managed_include_line}\n"
        )
        atomic_write_private_text(self.my_cnf_path, content)
        return sizing

    @property
    def listen_options(self) -> str:
        """The [mysqld] options for where clients connect from: this host only."""
        return "bind-address = 127.0.0.1\n"

    @staticmethod
    def _render_tuning_options(sizing: MariaDBMemorySizing, limits: MariaDBVariableLimits) -> str:
        """The [mysqld] options Frappe needs and the memory sizing, wherever the server runs."""
        return (
            "default-storage-engine = InnoDB\n"
            "character-set-server = utf8mb4\n"
            "collation-server = utf8mb4_unicode_ci\n"
            "character-set-client-handshake = OFF\n"
            "local-infile = OFF\n"
            "max-allowed-packet = 512M\n"
            "\n"
            f"innodb-buffer-pool-size = {sizing.innodb_buffer_pool_mb}M\n"
            f"innodb-buffer-pool-size-max = {limits.innodb_buffer_pool_max_mb}M\n"
            f"innodb-buffer-pool-size-auto-min = {limits.innodb_buffer_pool_min_mb}M\n"
            f"innodb-log-file-size = {sizing.innodb_log_file_mb}M\n"
            "innodb-flush-log-at-trx-commit = 1\n"
            "innodb-print-all-deadlocks = ON\n"
            "innodb-stats-persistent-sample-pages = 256\n"
            "innodb-strict-mode = ON\n"
            "innodb-snapshot-isolation = OFF\n"
            f"key-buffer-size = {sizing.key_buffer_mb}M\n"
            f"aria-pagecache-buffer-size = {sizing.aria_pagecache_mb}M\n"
            f"max-connections = {sizing.max_connections}\n"
            "slave-connections-needed-for-purge = 0\n"
            "tmp-table-size = 32M\n"
            "max-heap-table-size = 32M\n"
        )

    @property
    def _managed_include_line(self) -> str:
        """The my.cnf line that includes the managed config."""
        return f"!include {self.managed_cnf_path}"

    def ensure_managed_config(self) -> None:
        """Create the variable-editor option file and include it from my.cnf.

        Existing Pilot installations predate managed.cnf, so the first guarded
        configuration action migrates their generated option file in place.
        """
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self._ensure_managed_cnf()
        if not self.my_cnf_path.is_file():
            raise DatabaseError("Pilot's MariaDB option file is missing.")

        content = self.my_cnf_path.read_text(encoding="utf-8")
        if any(line.strip() == self._managed_include_line for line in content.splitlines()):
            return
        migrated = f"{content.rstrip()}\n\n{self._managed_include_line}\n"
        atomic_write_private_text(self.my_cnf_path, migrated)

    def _ensure_managed_cnf(self) -> None:
        """Create an empty managed config if it is missing."""
        if self.has_managed_config():
            return
        self.write_managed_config(self._render_managed_options({}))

    def has_managed_config(self) -> bool:
        """Whether the variable-editor option file exists."""
        return self.managed_cnf_path.exists()

    def read_managed_config(self) -> str:
        """The text of the variable-editor option file."""
        return self.managed_cnf_path.read_text(encoding="utf-8")

    def write_managed_config(self, content: str) -> None:
        """Replace the variable-editor option file."""
        atomic_write_private_text(self.managed_cnf_path, content)

    @staticmethod
    def _render_managed_options(options: dict[str, str]) -> str:
        """The managed config text."""
        lines = ["# Managed by Pilot's database variable editor.\n".rstrip(), "[mysqld]"]
        lines.extend(f"{name} = {options[name]}" for name in sorted(options))
        return "\n".join(lines) + "\n"

    def _read_managed_options(self) -> dict[str, str]:
        """The options in the managed config."""
        try:
            content = self.read_managed_config()
        except OSError as exc:
            raise DatabaseError("Pilot's managed MariaDB configuration is invalid.") from exc
        return self.parse_managed_options(content)

    @staticmethod
    def parse_managed_options(content: str) -> dict[str, str]:
        """The options in managed config text; raise unless it holds only well-formed [mysqld] options."""
        parser = _ManagedCnfParser(
            interpolation=None,
            strict=True,
            delimiters=("=",),
            comment_prefixes=("#", ";"),
        )
        try:
            parser.read_string(content)
        except configparser.Error as exc:
            raise DatabaseError("Pilot's managed MariaDB configuration is invalid.") from exc
        if parser.sections() != ["mysqld"]:
            raise DatabaseError("Pilot's managed MariaDB configuration must contain only [mysqld].")

        options: dict[str, str] = {}
        for raw_name, raw_value in parser.items("mysqld"):
            name = raw_name.strip().lower().replace("_", "-")
            value = raw_value.strip()
            if not re.fullmatch(r"^[a-z0-9][a-z0-9-]*$", name) or "\n" in value or "\r" in value:
                raise DatabaseError("Pilot's managed MariaDB configuration contains an invalid option.")
            if name in options:
                raise DatabaseError(f"Pilot's managed MariaDB configuration repeats '{name}'.")
            options[name] = value
        return options

    def _write_managed_option(self, name: str, value: str) -> None:
        """Save one managed option."""
        self._write_managed_options({name: value})

    def _write_managed_options(self, changes: dict[str, str]) -> None:
        """Save managed options."""
        options = self._read_managed_options()
        options.update(changes)
        self.write_managed_config(self._render_managed_options(options))

    @contextmanager
    def database_action_lock(self):
        """Serialize host-wide database mutations, including across benches."""
        self.config_dir.mkdir(parents=True, exist_ok=True)
        stack = ExitStack()
        try:
            stack.enter_context(exclusive_file_lock(self.action_lock_path, blocking=False))
        except BlockingIOError as exc:
            raise DatabaseError("Another database action is already running on this server.") from exc
        with stack:
            yield

    def restart_managed_server(self) -> None:
        """Restart the managed server and wait until it is healthy."""
        self._require_managed_server()
        with self.database_action_lock():
            self._restart_and_wait_healthy()

    def tune_to_host(self) -> MariaDBMemorySizing:
        """Rewrite my.cnf and the unit memory limits for this host's memory, and apply them live.

        A server copied from a snapshot or moved to a resized VM keeps the old host's sizing.
        Every sized variable is dynamic, so the running server needs no restart.
        """
        self._require_linux_managed_server()
        with self.database_action_lock():
            return self.tune_to_host_locked()

    def tune_to_host_locked(self) -> MariaDBMemorySizing:
        """`tune_to_host` for a caller that already holds `database_action_lock`."""
        self._require_linux_managed_server()
        self._drop_oversized_buffer_pool_override()
        sizing = self._write_config()
        self._wait_until_healthy()
        current_max = self._unit_memory_mb("MemoryMax")
        # Raise the limits before MariaDB grows, and lower them only after it shrinks.
        if current_max is not None and sizing.memory_max_mb >= current_max:
            self._set_runtime_memory_limits(sizing)
            self._apply_live_sizing(sizing)
        else:
            self._apply_live_sizing(sizing)
            if not self._has_released_memory(sizing):
                return sizing
            self._set_runtime_memory_limits(sizing)
        # Last, so a failed or deferred attempt leaves the old unit for the next sizing to retry.
        self._install_unit(sizing)
        return sizing

    @property
    def sized_for_memory_mb(self) -> int | None:
        """The host memory my.cnf was sized for, or None when it is not recorded."""
        match = self.sized_for.search(self.my_cnf_path.read_text()) if self.my_cnf_path.exists() else None
        return int(match.group(1)) if match else None

    def size_for_host(self) -> MariaDBMemorySizing | None:
        """Size the server again before it starts when the host memory or the unit limits no
        longer match the sizing. Run by the sizing unit."""
        if HostPlatform().is_macos or self.is_on_another_host or not self.my_cnf_path.exists():
            return None
        sized_for = self.sized_for_memory_mb
        if sized_for is not None and abs(self._total_memory_mb() - sized_for) < 100:
            # tune_to_host leaves the old unit when a shrink must wait.
            sized_unit = self._render_unit(calculate_mariadb_memory(sized_for, self.memory_share))
            if self.unit_path.exists() and self.unit_path.read_text() == sized_unit:
                return None
        self._drop_oversized_buffer_pool_override()
        sizing = self._write_config()
        # Runtime properties apply now; a daemon-reload while systemd starts MariaDB would block.
        self.unit_path.write_text(self._render_unit(sizing))
        self._set_runtime_memory_limits(sizing)
        return sizing

    def install_sizing_unit(self) -> None:
        """Install the startup hook and the memory limits."""
        self.memory.install_startup_hook()
        run_command(self._systemctl("daemon-reload"), env=self._systemctl_env())
        run_command(self._systemctl("enable", "pilot-mariadb-sizing.service"), env=self._systemctl_env())

    def _drop_oversized_buffer_pool_override(self) -> None:
        """A buffer pool size saved on a larger host does not fit this one, so the sizing takes over."""
        options = self._read_managed_options() if self.has_managed_config() else {}
        saved = options.get("innodb-buffer-pool-size", "")
        limit_mb = self.variable_limits().innodb_buffer_pool_max_mb
        if not saved.removesuffix("M").isdigit() or int(saved.removesuffix("M")) <= limit_mb:
            return
        for name in (
            "innodb-buffer-pool-size",
            "innodb-buffer-pool-size-auto-min",
            "innodb-buffer-pool-size-max",
        ):
            options.pop(name, None)
        self.write_managed_config(self._render_managed_options(options))

    def _apply_live_sizing(self, sizing: MariaDBMemorySizing) -> None:
        """Apply the memory sizing to the running server."""
        overrides = set(self._read_managed_options())
        connection = self.connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT @@GLOBAL.innodb_buffer_pool_size, @@GLOBAL.innodb_buffer_pool_size_max"
                )
                current_pool, pool_max = cursor.fetchone()
                for name, value in live_sizing_values(sizing, current_pool, pool_max, overrides):
                    cursor.execute(f"SET GLOBAL {name} = %s", (value,))
        except Exception as exc:
            raise DatabaseError("Could not apply the MariaDB sizing to the running server.") from exc
        finally:
            connection.close()

    def _has_released_memory(self, sizing: MariaDBMemorySizing) -> bool:
        """Wait until MariaDB uses less than the new soft limit, so a lower hard limit cannot
        kill it. False when the memory stays high or cannot be read."""
        deadline = time.monotonic() + 60
        while (usage := self._unit_memory_mb("MemoryCurrent")) is None or usage >= sizing.memory_high_mb:
            if time.monotonic() >= deadline:
                logging.getLogger(__name__).warning(
                    "MariaDB memory use is unknown or above %s MiB; its memory limits stay until a later attempt.",
                    sizing.memory_high_mb,
                )
                return False
            time.sleep(1)
        return True

    def size_aria_pagecache(self) -> None:
        """Write the sized Aria cache for the next start."""
        if HostPlatform().is_macos or self.is_on_another_host or not self.my_cnf_path.exists():
            return
        if "aria-pagecache-buffer-size" in self.my_cnf_path.read_text():
            return
        with self.database_action_lock():
            self._write_config()

    def write_log_files(self) -> None:
        """Write the error and slow log settings for the next start. Deadlocks and slow queries are read from those files."""
        if HostPlatform().is_macos or self.is_on_another_host or not self.my_cnf_path.exists():
            return
        if "slow-query-log-file" in self.my_cnf_path.read_text():
            return
        with self.database_action_lock():
            self._write_config()

    def keep_out_of_swap(self) -> None:
        """Set MemorySwapMax to 0, live first and then in the unit file, so a failed attempt can retry."""
        if HostPlatform().is_macos or self.is_on_another_host or not self.unit_path.exists():
            return
        env = self._systemctl_env()
        run_command(self._systemctl("set-property", "--runtime", self._UNIT_NAME, "MemorySwapMax=0"), env=env)
        current = self.unit_path.read_text()
        unit = re.sub(r"^MemorySwapMax=.*$", "MemorySwapMax=0", current, flags=re.M)
        if unit != current:
            self.unit_path.write_text(unit)
            run_command(self._systemctl("daemon-reload"), env=env)

    def raise_memory_high(self) -> bool:
        """Raise the unit's MemoryHigh to `memory_high_for` its MemoryMax, on disk and live.
        Never lowers a limit or restarts the server. Returns whether anything changed."""
        if HostPlatform().is_macos or self.is_on_another_host or not self.unit_path.exists():
            return False
        current_high = self._unit_memory_mb("MemoryHigh")
        current_max = self._unit_memory_mb("MemoryMax")
        if current_high is None or current_max is None:
            return False
        memory_high_mb = memory_high_for(current_max)
        if memory_high_mb <= current_high:
            return False
        unit = re.sub(
            r"^MemoryHigh=.*$", f"MemoryHigh={memory_high_mb}M", self.unit_path.read_text(), flags=re.M
        )
        self.unit_path.write_text(unit)
        env = self._systemctl_env()
        run_command(self._systemctl("daemon-reload"), env=env)
        run_command(
            self._systemctl("set-property", "--runtime", self._UNIT_NAME, f"MemoryHigh={memory_high_mb}M"),
            env=env,
        )
        return True

    def _set_runtime_memory_limits(self, sizing: MariaDBMemorySizing) -> None:
        """Set the unit memory limits until the next restart."""
        run_command(
            self._systemctl(
                "set-property",
                "--runtime",
                self._UNIT_NAME,
                f"MemoryHigh={sizing.memory_high_mb}M",
                f"MemoryMax={sizing.memory_max_mb}M",
                "MemorySwapMax=0",
            ),
            env=self._systemctl_env(),
        )

    def _unit_memory_mb(self, name: str) -> int | None:
        """A unit memory property in MB, or None when unset."""
        result = run_command(
            self._systemctl("show", self._UNIT_NAME, f"--property={name}", "--value"),
            env=self._systemctl_env(),
            timeout=30,
        )
        value = result.stdout.strip()
        # systemd prints "[not set]" for an unknown value and "infinity" for no limit.
        return int(value) // self.mebibyte if value.isdigit() else None

    def performance_schema_enabled(self) -> bool:
        """Whether the Performance Schema is on."""
        connection = None
        try:
            connection = self.connect()
            with connection.cursor() as cursor:
                cursor.execute("SELECT @@GLOBAL.performance_schema")
                row = cursor.fetchone()
        except Exception as exc:
            raise DatabaseError("Could not read the Performance Schema state.") from exc
        finally:
            if connection is not None:
                connection.close()
        if not row:
            raise DatabaseError("Could not read the Performance Schema state.")
        return bool(row[0])

    def set_performance_schema(
        self,
        enabled: bool,
        restart_executor: Callable[[Callable[[], None]], None] | None = None,
    ) -> bool:
        """Persist, restart, verify, and roll back a Performance Schema change."""
        if type(enabled) is not bool:
            raise DatabaseError("Performance Schema must be either enabled or disabled.")
        if HostPlatform().is_macos:
            raise DatabaseError("Pilot-managed MariaDB configuration actions require Linux.")
        self._require_managed_server()

        with self.database_action_lock():
            if not self.is_healthy():
                raise DatabaseError("MariaDB is not reachable with Pilot's admin credentials.")
            previous_enabled = self.performance_schema_enabled()
            if previous_enabled == enabled:
                return False

            self.ensure_managed_config()
            previous_content = self.read_managed_config()
            self._write_managed_option("performance-schema", "ON" if enabled else "OFF")

            try:
                if restart_executor is None:
                    self._restart_and_wait_healthy()
                else:
                    restart_executor(self._restart_and_wait_healthy)
                self._verify_performance_schema(enabled, "apply the requested")
            except Exception as apply_error:
                self._rollback_performance_schema(
                    previous_content,
                    previous_enabled,
                    apply_error,
                )
            return True

    @property
    def host_memory_mb(self) -> int:
        """The host memory in MB."""
        return self._total_memory_mb()

    @property
    def memory_share(self) -> float:
        """The share of its host's memory the server may use. The benches keep the rest."""
        return self.config.memory_share

    def variable_limits(self) -> MariaDBVariableLimits:
        """The allowed range of each sized variable."""
        limits = calculate_mariadb_variable_limits(self._total_memory_mb(), self.memory_share)
        # Only Pilot's local unit has memory limits that cap the pool.
        if HostPlatform().is_macos or self.is_on_another_host:
            return limits
        maximum = self._unit_memory_mb("MemoryMax")
        if maximum is None:
            return limits
        buffer_pool_maximum = min(limits.innodb_buffer_pool_max_mb, maximum - 1)
        return replace(
            limits,
            innodb_buffer_pool_max_mb=buffer_pool_maximum,
            innodb_buffer_pool_recommended_mb=min(
                limits.innodb_buffer_pool_recommended_mb, buffer_pool_maximum
            ),
        )

    def innodb_buffer_pool_size_mb(self) -> int:
        """The InnoDB buffer pool size in MB."""
        return self._read_global_integer("innodb_buffer_pool_size") // self.mebibyte

    def innodb_buffer_pool_size_max_mb(self) -> int:
        """The largest InnoDB buffer pool size in MB."""
        return self._read_global_integer("innodb_buffer_pool_size_max") // self.mebibyte

    def max_connections(self) -> int:
        """The max_connections value."""
        return self._read_global_integer("max_connections")

    def set_innodb_buffer_pool_size(self, size_mb: int) -> bool:
        """Apply a live resize when possible, otherwise restart for a larger 11.8 ceiling."""
        self._require_integer(size_mb, "InnoDB Buffer Pool size")
        self._require_linux_managed_server()

        with self.database_action_lock():
            self._require_healthy_server()
            limits = self.variable_limits()
            self._validate_innodb_buffer_pool_size(size_mb, limits)
            previous_size_mb = self.innodb_buffer_pool_size_mb()
            dynamic_max_mb = self.innodb_buffer_pool_size_max_mb()

            self.ensure_managed_config()
            previous_content = self.read_managed_config()
            changes = {
                "innodb-buffer-pool-size": f"{size_mb}M",
                "innodb-buffer-pool-size-auto-min": f"{limits.innodb_buffer_pool_min_mb}M",
                "innodb-buffer-pool-size-max": f"{limits.innodb_buffer_pool_max_mb}M",
            }
            current_options = self._read_managed_options()
            if previous_size_mb == size_mb and all(
                current_options.get(name) == value for name, value in changes.items()
            ):
                return False

            restart_required = size_mb > dynamic_max_mb
            self._write_managed_options(changes)
            try:
                if restart_required:
                    self._restart_and_wait_healthy()
                elif previous_size_mb != size_mb:
                    self._set_global_integer("innodb_buffer_pool_size", size_mb * self.mebibyte)
                self._verify_global_integer(
                    "innodb_buffer_pool_size",
                    size_mb * self.mebibyte,
                    "InnoDB Buffer Pool size",
                )
                if self.innodb_buffer_pool_size_max_mb() < size_mb:
                    raise DatabaseError(
                        "MariaDB's InnoDB Buffer Pool ceiling is lower than the requested size."
                    )
            except Exception as apply_error:
                self._rollback_integer_variable(
                    previous_content,
                    "innodb_buffer_pool_size",
                    previous_size_mb * self.mebibyte,
                    "InnoDB Buffer Pool size",
                    restart_required,
                    apply_error,
                )
            return True

    def set_max_connections(self, max_connections: int) -> bool:
        """Persist and apply MariaDB's dynamic connection ceiling."""
        self._require_integer(max_connections, "Max DB connections")
        self._require_linux_managed_server()

        with self.database_action_lock():
            self._require_healthy_server()
            limits = self.variable_limits()
            self._validate_max_connections(max_connections, limits)
            previous_max_connections = self.max_connections()

            self.ensure_managed_config()
            previous_content = self.read_managed_config()
            current_options = self._read_managed_options()
            requested_value = str(max_connections)
            if (
                previous_max_connections == max_connections
                and current_options.get("max-connections") == requested_value
            ):
                return False

            self._write_managed_option("max-connections", requested_value)
            try:
                if previous_max_connections != max_connections:
                    self._set_global_integer("max_connections", max_connections)
                self._verify_global_integer(
                    "max_connections",
                    max_connections,
                    "Max DB connections",
                )
            except Exception as apply_error:
                self._rollback_integer_variable(
                    previous_content,
                    "max_connections",
                    previous_max_connections,
                    "Max DB connections",
                    False,
                    apply_error,
                )
            return True

    def global_variable_values(self, variable_names: Iterable[str]) -> dict[str, str]:
        """Read known variables in one query without interpolating their names."""
        names = tuple(dict.fromkeys(variable_names))
        unsupported = set(names) - MARIADB_VARIABLE_NAMES
        if unsupported:
            name = sorted(unsupported)[0]
            raise DatabaseError(f"Pilot cannot read MariaDB variable '{name}'.")
        if not names:
            return {}

        placeholders = ", ".join(["%s"] * len(names))
        connection = None
        try:
            connection = self.connect()
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT VARIABLE_NAME, VARIABLE_VALUE "
                    "FROM information_schema.GLOBAL_VARIABLES "
                    f"WHERE VARIABLE_NAME IN ({placeholders})",
                    names,
                )
                rows = cursor.fetchall()
        except Exception as exc:
            raise DatabaseError("Could not read MariaDB configuration variables.") from exc
        finally:
            if connection is not None:
                connection.close()
        return {str(name).lower(): str(value) for name, value in rows}

    def set_configuration_variable(self, name: str, value: MariaDBValue) -> bool:
        """Persist, apply, verify, and roll back one safe dynamic variable."""
        spec = self._configuration_variable_spec(name)
        try:
            requested = MariaDBVariableValidator(spec).validate_input(value)
        except ValueError as exc:
            raise DatabaseError(str(exc)) from exc
        if not spec.dynamic:
            raise DatabaseError(f"MariaDB variable '{name}' cannot be changed while running.")
        self._require_linux_managed_server()

        with self.database_action_lock():
            self._require_healthy_server()
            previous = self._read_configuration_variable(name)
            if previous == requested:
                return False

            self.ensure_managed_config()
            previous_content = self.read_managed_config()
            self._write_managed_option(
                spec.option_name, MariaDBVariableValidator(spec).option_value(requested)
            )
            try:
                self._set_configuration_variable(name, requested)
                self._verify_configuration_variable(name, requested)
            except Exception as apply_error:
                self._rollback_configuration_variable(
                    previous_content,
                    name,
                    previous,
                    apply_error,
                )
            return True

    def _read_configuration_variable(self, name: str) -> MariaDBValue:
        """The server value of a config variable."""
        spec = self._configuration_variable_spec(name)
        raw_value = self.global_variable_values((name,)).get(name)
        if raw_value is None:
            raise DatabaseError(f"MariaDB variable '{name}' is not exposed by the installed MariaDB version.")
        try:
            return MariaDBVariableValidator(spec).parse_server_value(raw_value)
        except ValueError as exc:
            raise DatabaseError(str(exc)) from exc

    def _set_configuration_variable(self, name: str, value: MariaDBValue) -> None:
        """Set a config variable on the running server."""
        spec = self._configuration_variable_spec(name)
        try:
            validated = MariaDBVariableValidator(spec).validate_input(value)
        except ValueError as exc:
            raise DatabaseError(str(exc)) from exc
        sql_value = int(validated) if type(validated) is bool else validated
        connection = None
        try:
            connection = self.connect()
            with connection.cursor() as cursor:
                cursor.execute(f"SET GLOBAL {spec.name} = %s", (sql_value,))
        except Exception as exc:
            raise DatabaseError(f"Could not update MariaDB variable '{name}'.") from exc
        finally:
            if connection is not None:
                connection.close()

    def _verify_configuration_variable(self, name: str, expected: MariaDBValue) -> None:
        """Raise when the server did not apply the value."""
        if self._read_configuration_variable(name) != expected:
            raise DatabaseError(f"MariaDB did not apply the requested value for '{name}'.")

    def _rollback_configuration_variable(
        self,
        previous_content: str,
        name: str,
        previous_value: MariaDBValue,
        apply_error: Exception,
    ) -> NoReturn:
        """Restore the previous config and value after a failed change."""
        try:
            self.write_managed_config(previous_content)
            self._set_configuration_variable(name, previous_value)
            self._verify_configuration_variable(name, previous_value)
        except Exception as rollback_error:
            raise DatabaseError(
                f"Could not apply MariaDB variable '{name}', and restoring the previous "
                f"configuration also failed: {rollback_error}"
            ) from apply_error
        raise DatabaseError(
            f"Could not apply MariaDB variable '{name}'. The previous configuration was restored."
        ) from apply_error

    @staticmethod
    def _configuration_variable_spec(name: str):
        """The spec of an editable variable; raise for others."""
        if name not in GENERIC_EDITABLE_MARIADB_VARIABLE_NAMES:
            raise DatabaseError(f"Pilot cannot change MariaDB variable '{name}'.")
        return mariadb_variable_spec(name)

    def _read_global_integer(self, variable: str) -> int:
        """The server value of an integer variable."""
        self._require_supported_integer_variable(variable)
        connection = None
        try:
            connection = self.connect()
            with connection.cursor() as cursor:
                cursor.execute(f"SELECT @@GLOBAL.{variable}")
                row = cursor.fetchone()
        except Exception as exc:
            raise DatabaseError(f"Could not read MariaDB variable '{variable}'.") from exc
        finally:
            if connection is not None:
                connection.close()
        if not row or type(row[0]) is bool or not isinstance(row[0], int):
            raise DatabaseError(f"MariaDB variable '{variable}' did not return an integer.")
        return row[0]

    def _set_global_integer(self, variable: str, value: int) -> None:
        """Set an integer variable on the running server."""
        self._require_supported_integer_variable(variable)
        connection = None
        try:
            connection = self.connect()
            with connection.cursor() as cursor:
                cursor.execute(f"SET GLOBAL {variable} = %s", (value,))
        except Exception as exc:
            raise DatabaseError(f"Could not update MariaDB variable '{variable}'.") from exc
        finally:
            if connection is not None:
                connection.close()

    def _verify_global_integer(self, variable: str, expected: int, label: str) -> None:
        """Raise when the server did not apply the value."""
        if self._read_global_integer(variable) != expected:
            raise DatabaseError(f"MariaDB did not apply the requested {label}.")

    def _rollback_integer_variable(
        self,
        previous_content: str,
        variable: str,
        previous_value: int,
        label: str,
        restart_required: bool,
        apply_error: Exception,
    ) -> NoReturn:
        """Restore the previous config and value after a failed change."""
        try:
            self.write_managed_config(previous_content)
            if restart_required:
                self._restart_and_wait_healthy()
            if self._read_global_integer(variable) != previous_value:
                self._set_global_integer(variable, previous_value)
            self._verify_global_integer(variable, previous_value, f"previous {label}")
        except Exception as rollback_error:
            raise DatabaseError(
                f"Could not apply the {label}, and restoring the previous configuration "
                f"also failed: {rollback_error}"
            ) from apply_error
        raise DatabaseError(
            f"Could not apply the {label}. The previous configuration was restored."
        ) from apply_error

    @staticmethod
    def _validate_innodb_buffer_pool_size(
        size_mb: int,
        limits: MariaDBVariableLimits,
    ) -> None:
        """Raise when the buffer pool size is out of range."""
        if size_mb < limits.innodb_buffer_pool_min_mb:
            raise DatabaseError(
                f"InnoDB Buffer Pool size cannot be less than {limits.innodb_buffer_pool_min_mb} MB."
            )
        if size_mb > limits.innodb_buffer_pool_max_mb:
            raise DatabaseError(
                "InnoDB Buffer Pool size cannot be greater than "
                f"{limits.innodb_buffer_pool_max_mb} MB on this server."
            )

    @staticmethod
    def _validate_max_connections(
        max_connections: int,
        limits: MariaDBVariableLimits,
    ) -> None:
        """Raise when max_connections is out of range."""
        if max_connections < limits.max_connections_min:
            raise DatabaseError(f"Max DB connections must be at least {limits.max_connections_min}.")
        if max_connections > limits.max_connections_max:
            raise DatabaseError(
                f"Max DB connections cannot be greater than {limits.max_connections_max} on this server."
            )

    @staticmethod
    def _require_integer(value: int, label: str) -> None:
        """Raise unless the value is an int."""
        if type(value) is not int:
            raise DatabaseError(f"{label} must be a whole number.")

    @staticmethod
    def _require_supported_integer_variable(variable: str) -> None:
        """Raise unless Pilot can change the variable."""
        if variable not in MariaDBManager.global_integer_variables:
            raise DatabaseError(f"Pilot cannot change MariaDB variable '{variable}'.")

    def _require_linux_managed_server(self) -> None:
        """Raise unless this is a managed server on Linux."""
        if HostPlatform().is_macos:
            raise DatabaseError("Pilot-managed MariaDB configuration actions require Linux.")
        self._require_managed_server()

    def _require_healthy_server(self) -> None:
        """Raise when the server is not reachable."""
        if not self.is_healthy():
            raise DatabaseError("MariaDB is not reachable with Pilot's admin credentials.")

    def _verify_performance_schema(self, expected: bool, operation: str) -> None:
        """Raise when the Performance Schema state does not match."""
        if self.performance_schema_enabled() != expected:
            raise DatabaseError(f"MariaDB did not {operation} Performance Schema state.")

    def _rollback_performance_schema(
        self,
        previous_content: str,
        previous_enabled: bool,
        apply_error: Exception,
    ) -> NoReturn:
        """Restore the previous config after a failed Performance Schema change."""
        try:
            self.write_managed_config(previous_content)
            self._restart_and_wait_healthy()
            self._verify_performance_schema(previous_enabled, "restore the previous")
        except Exception as rollback_error:
            raise DatabaseError(
                "Could not apply the Performance Schema change, and restoring the previous "
                f"configuration also failed: {rollback_error}"
            ) from apply_error
        raise DatabaseError(
            "Could not apply the Performance Schema change. The previous configuration was restored."
        ) from apply_error

    def _require_managed_server(self) -> None:
        """Raise unless Pilot manages an installed server."""
        if self.config.existing:
            raise DatabaseError("Pilot cannot change an external MariaDB server.")
        if not self.is_installed():
            raise DatabaseError("MariaDB is not installed on this server.")
        if not self.is_provisioned():
            raise DatabaseError("Pilot's MariaDB server has not been provisioned.")

    def _restart_and_wait_healthy(self) -> None:
        """Restart the server and wait until it is healthy."""
        if not HostPlatform().is_macos:
            self._reset_failed_state()
        self.restart()
        self._wait_until_healthy()

    def _wait_until_healthy(self, timeout: float = 30.0) -> None:
        """Wait until the server is healthy; raise on timeout."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.is_healthy():
                return
            time.sleep(0.5)
        raise DatabaseError(f"MariaDB did not become healthy within {timeout:.0f}s.")

    def is_healthy(self) -> bool:
        """Whether Pilot can connect and run a query."""
        import pymysql

        try:
            connection = self.connect()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1")
                    return cursor.fetchone() is not None
            finally:
                connection.close()
        except (pymysql.Error, OSError):
            return False

    def _total_memory_mb(self) -> int:
        """The host memory in MB."""
        try:
            pages = os.sysconf("SC_PHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError) as exc:
            raise DatabaseError("Could not detect total system memory for MariaDB sizing.") from exc
        total_memory_mb = pages * page_size // (1024 * 1024)
        if total_memory_mb <= 0:
            raise DatabaseError("Could not detect total system memory for MariaDB sizing.")
        return total_memory_mb

    def _install_unit(
        self, sizing: MariaDBMemorySizing, *, preserve_swap_limit: bool = False, reload_manager: bool = True
    ) -> None:
        """Write the user systemd unit."""
        self.user_unit_dir.mkdir(parents=True, exist_ok=True)
        content = self._render_unit(sizing)
        if preserve_swap_limit:
            swap_limits = "".join(
                f"{line}\n"
                for line in self.unit_path.read_text().splitlines()
                if line.strip().startswith("MemorySwapMax=")
            )
            content = content.replace("MemorySwapMax=0\n", swap_limits)
        atomic_write_private_text(self.unit_path, content)
        self.memory.write_limits(sizing.memory_high_mb, sizing.memory_max_mb)
        self.memory.install_startup_hook()
        if reload_manager:
            run_command(self._systemctl("daemon-reload"), env=self._systemctl_env())

    def _render_unit(self, sizing: MariaDBMemorySizing) -> str:
        """The user systemd unit text."""
        mariadbd = (
            HostPlatform().get_executable_path("mariadbd")
            or HostPlatform().get_executable_path("mysqld")
            or "/usr/sbin/mariadbd"
        )
        return (
            "[Unit]\n"
            "Requires=pilot-mariadb-sizing.service\n"
            "After=pilot-mariadb-sizing.service\n"
            "Description=MariaDB (pilot, user-owned)\n\n"
            "[Service]\n"
            f"{self.notify_service_lines}"
            # --defaults-file must be the first argument; it makes mariadbd
            # skip every system default file instead of layering over them.
            f"ExecStart={mariadbd} --defaults-file={self.my_cnf_path}\n"
            "LimitNOFILE=65535\n"
            f"MemoryHigh={sizing.memory_high_mb}M\n"
            f"MemoryMax={sizing.memory_max_mb}M\n"
            "MemorySwapMax=0\n"
            "Restart=on-failure\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )

    def is_reachable(self) -> bool:
        """Whether the server accepts connections."""
        if not self.is_running():
            return False
        if HostPlatform().is_macos:
            # Homebrew owns the socket location here, not socket_path() (our
            # own state_dir, only ever created for the Linux systemd unit) -
            # is_running() is the only signal we have.
            return True
        return Path(self.socket_path).exists()

    def is_unsecured(self) -> bool:
        """True when the admin account is still reachable without a password."""
        cmd = ["mariadb"]
        if not HostPlatform().is_macos:
            cmd.append(f"--socket={self.socket_path}")
        cmd += ["-u", self.config.admin_user, "--batch", "--skip-column-names", "-e", "SELECT 1"]
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.client_timeout,
            )
        except subprocess.TimeoutExpired:
            return False
        return result.returncode == 0

    def has_valid_credentials(self, password: str | None = None) -> bool:
        """Check admin credentials using MYSQL_PWD, never argv."""
        pw = self.config.root_password if password is None else password
        try:
            result = subprocess.run(
                [*self._client_command(), "--skip-column-names", "-e", "SELECT 1"],
                env={**os.environ, "MYSQL_PWD": pw},
                capture_output=True,
                text=True,
                timeout=self.client_timeout,
            )
        except subprocess.TimeoutExpired:
            return False
        return result.returncode == 0

    def _client_command(self) -> list[str]:
        """Client argv for the admin account, over the socket when there is one."""
        return [
            "mariadb",
            f"--connect-timeout={self.client_timeout}",
            "-u",
            self.config.admin_user,
            "--batch",
            *self.server_arguments,
        ]

    @property
    def server_arguments(self) -> list[str]:
        """Where a client reaches the server: its socket, or its host and port. `mariadb-dump` takes them too."""
        if socket_path := self.client_socket:
            return [f"--socket={socket_path}"]
        if self.is_on_another_host or not HostPlatform().is_macos:
            return ["-h", self.config.host, "-P", str(self.config.port)]
        return []

    def run_admin_sql(self, sql: str) -> str:
        """Run statements as the admin account, with the password in MYSQL_PWD, and return the client's output."""
        return subprocess.run(
            self._client_command(),
            input=sql,
            text=True,
            check=True,
            capture_output=True,
            timeout=self.admin_sql_timeout,
            env={**os.environ, "MYSQL_PWD": self.config.root_password},
        ).stdout

    def recreate_database(self, db_name: str) -> None:
        """Drop and create an empty database. Grants name the database, so they survive."""
        database = db_name.replace("`", "")
        self.run_admin_sql(
            f"DROP DATABASE IF EXISTS `{database}`;\n"
            f"CREATE DATABASE `{database}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;"
        )

    def import_sql(self, db_name: str, dump: BufferedIOBase) -> None:
        """Pipe an SQL dump into `db_name` as it is read."""
        process = subprocess.Popen(
            [*self._client_command(), db_name.replace("`", "")],
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**os.environ, "MYSQL_PWD": self.config.root_password},
        )
        assert process.stdin is not None and process.stderr is not None
        try:
            while chunk := dump.read(1024 * 1024):
                process.stdin.write(chunk)
        except BrokenPipeError:
            pass  # the client exited; its stderr says why
        finally:
            process.stdin.close()
        error = process.stderr.read().decode(errors="replace").strip()
        if process.wait() != 0:
            raise DatabaseError(f"The database import failed: {error}")

    @contextmanager
    def temporary_setup_user(self, db_name: str):
        """A throwaway account holding only what frappe needs to build `db_name`.

        frappe takes its database credential on the command line, where every local
        process can read it, so the long-lived admin password must not go there. The
        host is '%' by default because the client may reach the server over a socket, over
        loopback, or from another host, and the account lives for one command.
        """
        import secrets

        user = f"pilot_setup_{secrets.token_hex(4)}"
        password = secrets.token_urlsafe(24)
        quoted_user = self._sql_quote(user)
        host = self._sql_quote(self.get_account_host())
        database = db_name.replace("`", "")
        self.run_admin_sql(
            "\n".join(
                [
                    f"CREATE USER {quoted_user}@{host} IDENTIFIED BY {self._sql_quote(password)};",
                    f"GRANT RELOAD, CREATE USER ON *.* TO {quoted_user}@{host};",
                    f"GRANT ALL PRIVILEGES ON `{database}`.* TO {quoted_user}@{host} WITH GRANT OPTION;",
                    "FLUSH PRIVILEGES;",
                ]
            )
        )
        try:
            yield user, password
        finally:
            self.run_admin_sql(f"DROP USER IF EXISTS {quoted_user}@{host};\nFLUSH PRIVILEGES;")

    def secure_installation(self) -> None:
        """Create/update the admin account and apply basic hardening."""
        if self.has_valid_credentials():
            return
        self._run_sql_as_superuser(
            self.get_admin_account_sql(
                self.config.admin_user, self.config.root_password, self.get_admin_host()
            )
        )

    def get_admin_account_sql(self, user: str, password: str, host: str) -> str:
        """SQL that creates or resets an admin account at `host` and drops what an install leaves open."""
        # admin_user can come from setup wizard input; quote it like a value.
        user = self._sql_quote(user)
        password = self._sql_quote(password)
        host = self._sql_quote(host)
        statements = [
            # Covers fresh installs and siblings that secured a different password.
            f"CREATE USER IF NOT EXISTS {user}@{host} IDENTIFIED BY {password};",
            f"ALTER USER {user}@{host} IDENTIFIED BY {password};",
            f"GRANT ALL PRIVILEGES ON *.* TO {user}@{host} WITH GRANT OPTION;",
            "DROP USER IF EXISTS ''@'localhost';",
            "DROP USER IF EXISTS ''@'%';",
            "DROP DATABASE IF EXISTS test;",
            "FLUSH PRIVILEGES;",
        ]
        return "\n".join(statements)

    def _run_sql_as_superuser(self, sql: str) -> None:
        """Run SQL as the database superuser; raise DatabaseError with the client's reason."""
        cmd = ["mariadb"]
        if not HostPlatform().is_macos:
            # mariadb-install-db grants this OS user unix_socket admin access.
            cmd.append(f"--socket={self.socket_path}")
        # macOS uses Homebrew's default socket, not our Linux state dir.
        try:
            subprocess.run(cmd, input=sql, text=True, check=True, capture_output=True)
        except subprocess.CalledProcessError as error:
            raise DatabaseError(f"MariaDB refused Pilot's superuser SQL: {error.stderr.strip()}") from error

    def get_admin_host(self) -> str:
        """The host part of the admin account. Pilot reaches its own server over the socket or loopback."""
        return "localhost"

    def get_account_host(self) -> str:
        """The host part of the setup and site accounts Pilot creates."""
        return "%"

    @staticmethod
    def _sql_quote(value: str) -> str:
        """Quote a value as a MariaDB string literal (escaping \\ and ')."""
        escaped = value.replace("\\", "\\\\").replace("'", "\\'")
        return f"'{escaped}'"

    @contextmanager
    def snapshot_lock(self):
        """Hold a global read lock."""
        connection = self.connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute("FLUSH TABLES WITH READ LOCK")
            yield
        finally:
            with connection.cursor() as cursor:
                cursor.execute("UNLOCK TABLES")
            connection.close()

    def connect(self, password: str | None = None, cursorclass=None):
        """Open an admin connection to the shared MariaDB server."""
        import pymysql

        socket = self.client_socket or None
        return pymysql.connect(
            host=self.config.host,
            port=self.config.port,
            user=self.config.admin_user,
            password=self.config.root_password if password is None else password,
            unix_socket=socket,
            cursorclass=cursorclass or pymysql.cursors.Cursor,
            connect_timeout=self.client_timeout,
            read_timeout=self.client_timeout,
            write_timeout=self.client_timeout,
            # PyMySQL 1.2 negotiates TLS by default; on loopback it only adds ~13 ms per connect.
            ssl_disabled=is_local_host(self.config.host, socket),
        )

    @property
    def site_host(self) -> str:
        """The host sites reach the server on over TCP. Pilot's server listens on 127.0.0.1, and MySQL clients
        take `localhost` to mean the default socket. macOS reaches Homebrew's server through that socket."""
        if self.is_on_another_host or HostPlatform().is_macos:
            return self.config.host
        return "127.0.0.1"

    @property
    def client_socket(self) -> str:
        """The socket clients should use, or an empty string for TCP."""
        if self.config.socket_path:
            return self.config.socket_path
        if self.is_on_another_host:
            return ""
        if not HostPlatform().is_macos and Path(self.socket_path).exists():
            return self.socket_path
        return ""


def main() -> None:
    """Entry point of the sizing unit: one MariaDB serves every bench of this host."""
    from pilot.config.common import CommonConfig
    from pilot.core.server import Server

    if sizing := MariaDBManager.for_config(CommonConfig.read(Server().benches_dir).mariadb).size_for_host():
        print(f"Sized MariaDB for {sizing.total_memory_mb} MiB of host memory.")
