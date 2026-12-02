from __future__ import annotations

from collections.abc import Callable
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.config.mariadb import MEMORY_SHARE_RANGE
from pilot.core.mariadb_memory import calculate_mariadb_memory
from pilot.exceptions import DatabaseError
from pilot.managers.database.mariadb import MariaDBManager
from pilot.managers.database.unassigned_mariadb import NOT_ATTACHED
from pilot.managers.platform import HostPlatform

if TYPE_CHECKING:
    from pilot.config import BenchConfig


RestartExecutor = Callable[[Callable[[], None]], None]


class DatabaseQuickActions:
    """Capability checks and guarded host-level database operations."""

    mariadb_only = "This action is available only when the bench uses MariaDB."
    unreachable = "MariaDB is not reachable with Pilot's admin credentials."

    external_mariadb = "Database actions are available only for Pilot-managed MariaDB instances."
    dedicated_server = "The database server has its own VM, so MariaDB uses all of the VM's memory."
    memory_share_step = 0.05

    def __init__(
        self,
        config: BenchConfig,
        manager: MariaDBManager | None = None,
    ) -> None:
        self.config = config
        self.manager = (
            manager
            if manager is not None
            else (MariaDBManager.for_config(config.mariadb) if config.db_type == "mariadb" else None)
        )

    def capabilities(self) -> dict:
        """Which quick actions are available, and why not."""
        engine_reason = self._engine_reason()
        if engine_reason:
            return self._unavailable_capabilities(engine_reason)
        if self.config.mariadb.existing:
            return self._unavailable_capabilities(self.external_mariadb)
        if self.config.mariadb.unassigned:
            return self._unavailable_capabilities(NOT_ATTACHED)

        server_reason = self.managed_server_reason
        # A remote server takes SQL over TCP, whatever the agent beside it answers.
        reachable = self._manager().is_healthy() if self.config.mariadb.remote or not server_reason else False
        restart = self._restart_capability()
        performance = self._performance_schema_capability(reachable, restart)
        configuration = self._configuration_capability(reachable)
        innodb_buffer_pool = self._innodb_buffer_pool_capability(configuration)
        max_connections = self._max_connections_capability(configuration)
        memory_share = self._memory_share_capability(configuration)
        manage_binlogs = self._manage_binlogs_capability(reachable)
        return {
            "engine": self.config.db_type,
            "managed": not self.config.mariadb.existing,
            "reachable": reachable,
            "actions": {
                "restart": {**restart, "requires_restart": True},
                "performance_schema": performance,
                "innodb_buffer_pool_size": innodb_buffer_pool,
                "max_connections": max_connections,
                "memory_share": memory_share,
                "manage_binlogs": manage_binlogs,
            },
        }

    def restart(self) -> None:
        """Restart the managed MariaDB server."""
        self.require_restart()
        self._manager().restart_managed_server()

    def set_performance_schema(
        self,
        enabled: bool,
        restart_executor: RestartExecutor | None = None,
    ) -> bool:
        """Turn the Performance Schema on or off."""
        if type(enabled) is not bool:
            raise DatabaseError("enabled must be a boolean.")
        self.require_performance_schema()
        return self._manager().set_performance_schema(enabled, restart_executor=restart_executor)

    def set_innodb_buffer_pool_size(self, size_mb: int) -> bool:
        """Set the InnoDB buffer pool size; return whether a restart is needed."""
        self.require_innodb_buffer_pool_size(size_mb)
        return self._manager().set_innodb_buffer_pool_size(size_mb)

    def set_max_connections(self, max_connections: int) -> bool:
        """Set max_connections; return whether a restart is needed."""
        self.require_max_connections(max_connections)
        return self._manager().set_max_connections(max_connections)

    def set_memory_share(self, memory_share: float, benches_root: Path) -> None:
        """Save the database's share of host memory for every bench and size MariaDB for it."""
        from pilot.config.common import CommonConfig

        self.require_memory_share(memory_share)
        manager = self._manager()
        with manager.database_action_lock():
            self.config.mariadb.memory_share = memory_share
            manager.tune_to_host_locked()
            self.config.mariadb.memory_high_mb = None
            self.config.mariadb.memory_max_mb = None
            with CommonConfig.open(benches_root) as common:
                common.mariadb.memory_share = memory_share
                common.mariadb.memory_high_mb = None
                common.mariadb.memory_max_mb = None

    def require_memory_share(self, memory_share: float) -> dict:
        """Raise when the memory share is out of range."""
        low, high = MEMORY_SHARE_RANGE
        if type(memory_share) not in (int, float) or not low <= memory_share <= high:
            raise ValueError(f"memory_share must be between {low} and {high}.")
        return self._require_available(self._memory_share_capability())

    def require_restart(self) -> dict:
        """Raise when a restart is not available."""
        return self._require_available(self._restart_capability())

    def require_performance_schema(self) -> dict:
        """Raise when the Performance Schema cannot be changed."""
        return self._require_available(self._performance_schema_capability())

    def require_innodb_buffer_pool_size(self, size_mb: int) -> dict:
        """Raise when the buffer pool size is invalid or cannot be changed."""
        if type(size_mb) is not int:
            raise ValueError("size_mb must be a whole number.")
        capability = self._innodb_buffer_pool_capability()
        self._require_available(capability)
        if size_mb < capability["min_mb"] or size_mb > capability["max_mb"]:
            raise ValueError(f"size_mb must be between {capability['min_mb']} and {capability['max_mb']} MB.")
        return capability

    def require_max_connections(self, max_connections: int) -> dict:
        """Raise when max_connections is invalid or cannot be changed."""
        if type(max_connections) is not int:
            raise ValueError("max_connections must be a whole number.")
        capability = self._max_connections_capability()
        self._require_available(capability)
        if max_connections < capability["min"] or max_connections > capability["max"]:
            raise ValueError(f"max_connections must be between {capability['min']} and {capability['max']}.")
        return capability

    def _performance_schema_capability(
        self,
        reachable: bool | None = None,
        restart: dict | None = None,
    ) -> dict:
        """Whether the Performance Schema can be changed, and its state."""
        restart = restart or self._restart_capability()
        if not restart["available"]:
            return {
                **restart,
                "enabled": None,
                "requires_restart": True,
            }
        if not HostPlatform().is_linux:
            return {
                **self._capability(
                    False,
                    "Performance Schema configuration is available only for Pilot-managed MariaDB on Linux.",
                ),
                "enabled": None,
                "requires_restart": True,
            }

        manager = self._manager()
        reachable = manager.is_healthy() if reachable is None else reachable
        if not reachable:
            return {
                **self._capability(False, self.unreachable),
                "enabled": None,
                "requires_restart": True,
            }
        try:
            enabled = manager.performance_schema_enabled()
        except DatabaseError as exc:
            return {
                **self._capability(False, str(exc)),
                "enabled": None,
                "requires_restart": True,
            }
        return {
            **self._capability(True),
            "enabled": enabled,
            "requires_restart": True,
        }

    def _restart_capability(self) -> dict:
        """Whether the server can be restarted."""
        engine_reason = self._engine_reason()
        if engine_reason:
            return self._capability(False, engine_reason)
        if self.config.mariadb.existing:
            return self._capability(False, "Pilot cannot restart an external MariaDB server.")

        if self.managed_server_reason:
            return self._capability(False, self.managed_server_reason)
        return self._capability(True)

    def _configuration_capability(self, reachable: bool | None = None) -> dict:
        """Whether the server config can be changed."""
        engine_reason = self._engine_reason()
        if engine_reason:
            return self._capability(False, engine_reason)
        if self.config.mariadb.existing:
            return self._capability(
                False,
                "Pilot cannot change an external MariaDB server's configuration.",
            )
        if not HostPlatform().is_linux:
            return self._capability(
                False,
                "MariaDB configuration actions are available only on Linux.",
            )

        if self.managed_server_reason:
            return self._capability(False, self.managed_server_reason)
        reachable = self._manager().is_healthy() if reachable is None else reachable
        if not reachable:
            return self._capability(False, self.unreachable)
        return self._capability(True)

    def _innodb_buffer_pool_capability(self, configuration: dict | None = None) -> dict:
        """Whether the buffer pool size can be changed, with its range."""
        configuration = configuration or self._configuration_capability()
        if not configuration["available"]:
            return self._unavailable_innodb_buffer_pool(configuration["reason"])

        manager = self._manager()
        try:
            limits = manager.variable_limits()
            current_mb = manager.innodb_buffer_pool_size_mb()
            dynamic_max_mb = manager.innodb_buffer_pool_size_max_mb()
        except DatabaseError as exc:
            return self._unavailable_innodb_buffer_pool(str(exc))
        return {
            **self._capability(True),
            "current_mb": current_mb,
            "min_mb": limits.innodb_buffer_pool_min_mb,
            "max_mb": limits.innodb_buffer_pool_max_mb,
            "recommended_mb": limits.innodb_buffer_pool_recommended_mb,
            "dynamic_max_mb": dynamic_max_mb,
            "unit": "MB",
            "requires_restart": False,
        }

    def _max_connections_capability(self, configuration: dict | None = None) -> dict:
        """Whether max_connections can be changed, with its range."""
        configuration = configuration or self._configuration_capability()
        if not configuration["available"]:
            return self._unavailable_max_connections(configuration["reason"])

        manager = self._manager()
        try:
            limits = manager.variable_limits()
            current = manager.max_connections()
        except DatabaseError as exc:
            return self._unavailable_max_connections(str(exc))
        return {
            **self._capability(True),
            "current": current,
            "min": limits.max_connections_min,
            "max": limits.max_connections_max,
            "recommended": limits.max_connections_recommended,
            "requires_restart": False,
        }

    def _memory_share_capability(self, configuration: dict | None = None) -> dict:
        """Whether the memory share can be changed, with its range."""
        if self.config.mariadb.remote:
            return self._remote_memory_share()
        configuration = configuration or self._configuration_capability()
        if not configuration["available"]:
            return self._unavailable_memory_share(configuration["reason"])
        total_mb = self._manager().host_memory_mb
        low, high = MEMORY_SHARE_RANGE
        steps = []
        # The sizing each share gives, so a client never repeats the formula.
        for index in range(round((high - low) / self.memory_share_step) + 1):
            share = round(low + index * self.memory_share_step, 2)
            sizing = calculate_mariadb_memory(total_mb, share)
            steps.append(
                {
                    "share": share,
                    "innodb_buffer_pool_mb": sizing.innodb_buffer_pool_mb,
                    "memory_max_mb": sizing.memory_max_mb,
                }
            )
        return {
            **self._capability(True),
            "applicable": True,
            "current": self.config.mariadb.memory_share,
            "min": low,
            "max": high,
            "total_memory_mb": total_mb,
            "steps": steps,
            "requires_restart": False,
        }

    def _manage_binlogs_capability(self, reachable: bool) -> dict:
        """Whether the binlogs can be listed and purged. That is SQL only, so a remote server needs no agent."""
        if self.managed_server_reason and not self.config.mariadb.remote:
            return self._capability(False, self.managed_server_reason)
        return self._capability(reachable, "" if reachable else self.unreachable)

    def _remote_memory_share(self) -> dict:
        """No split to show or change: MariaDB has the database VM's memory to itself."""
        capability = {**self._unavailable_memory_share(self.dedicated_server), "applicable": False}
        # The agent reports the memory. Do not wait for an agent that did not answer once already.
        if self.managed_server_reason:
            return capability
        manager = self._manager()
        try:
            total_mb = manager.host_memory_mb
        except DatabaseError:
            return capability
        return {**capability, "current": manager.memory_share, "total_memory_mb": total_mb}

    @cached_property
    def managed_server_reason(self) -> str:
        """Why the managed server is not usable, or an empty string. For a remote server it is the agent's
        reason when the agent cannot be asked."""
        if self.config.mariadb.existing:
            return ""
        if self.config.mariadb.unassigned:
            return NOT_ATTACHED
        manager = self._manager()
        try:
            if not manager.is_installed():
                return "MariaDB is not installed on this server."
            if not manager.is_provisioned():
                return "Pilot's MariaDB server has not been provisioned."
        except DatabaseError as error:
            return str(error)
        return ""

    def _engine_reason(self) -> str:
        """Why the engine has no quick actions, or an empty string."""
        if self.config.db_type == "sqlite":
            return "SQLite does not have a shared database server."
        if self.config.db_type != "mariadb":
            return self.mariadb_only
        return ""

    def _unavailable_capabilities(self, reason: str) -> dict:
        """Every capability as unavailable for the reason."""
        unavailable = self._capability(False, reason)
        return {
            "engine": self.config.db_type,
            "managed": False,
            "reachable": False,
            "actions": {
                "restart": {**unavailable, "requires_restart": True},
                "performance_schema": {
                    **unavailable,
                    "enabled": None,
                    "requires_restart": True,
                },
                "innodb_buffer_pool_size": self._unavailable_innodb_buffer_pool(reason),
                "max_connections": self._unavailable_max_connections(reason),
                "memory_share": self._unavailable_memory_share(reason),
                "manage_binlogs": unavailable,
            },
        }

    def _manager(self) -> MariaDBManager:
        """The MariaDB manager; raise when there is none."""
        if self.manager is None:
            raise DatabaseError(self._engine_reason() or self.mariadb_only)
        return self.manager

    @staticmethod
    def _capability(available: bool, reason: str = "") -> dict:
        """A capability with its reason."""
        return {"available": available, "reason": reason}

    @classmethod
    def _unavailable_innodb_buffer_pool(cls, reason: str) -> dict:
        """The buffer pool capability as unavailable."""
        return {
            **cls._capability(False, reason),
            "current_mb": None,
            "min_mb": None,
            "max_mb": None,
            "recommended_mb": None,
            "dynamic_max_mb": None,
            "unit": "MB",
            "requires_restart": False,
        }

    @classmethod
    def _unavailable_max_connections(cls, reason: str) -> dict:
        """The max_connections capability as unavailable."""
        return {
            **cls._capability(False, reason),
            "current": None,
            "min": None,
            "max": None,
            "recommended": None,
            "requires_restart": False,
        }

    @classmethod
    def _unavailable_memory_share(cls, reason: str) -> dict:
        """The memory share capability as unavailable."""
        return {
            **cls._capability(False, reason),
            "applicable": True,
            "current": None,
            "min": None,
            "max": None,
            "total_memory_mb": None,
            "steps": [],
            "requires_restart": False,
        }

    @staticmethod
    def _require_available(capability: dict) -> dict:
        """The capability; raise its reason when it is unavailable."""
        if not capability["available"]:
            raise DatabaseError(capability["reason"])
        return capability
