from __future__ import annotations

from typing import TYPE_CHECKING

from pilot.core.database.configurations import DatabaseConfigurationChange, DatabaseConfigurations
from pilot.core.database.host import actions
from pilot.core.database.quick_actions import DatabaseQuickActions
from pilot.core.peer.action import ActionRegistry, NoRequest, ProgressReporter

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pilot.config import BenchConfig


class DatabaseActionHandlers:
    """Runs the database actions. It runs on the host that runs the database server, so it is the
    only caller of the database managers that the rest of Pilot reaches through DatabaseHost."""

    def __init__(self, config: BenchConfig, benches_root: Path) -> None:
        self.config = config
        self.benches_root = benches_root

    @property
    def registry(self) -> ActionRegistry:
        """The database actions this host serves."""
        registry = ActionRegistry()
        registry.register(actions.GET_STATUS, self.get_status)
        registry.register(actions.RESTART, self.restart)
        registry.register(actions.GET_QUICK_ACTIONS, self.get_quick_actions)
        registry.register(actions.CHECK_RESTART, self.check_restart)
        registry.register(actions.CHECK_PERFORMANCE_SCHEMA, self.check_performance_schema)
        registry.register(actions.CHECK_INNODB_BUFFER_POOL_SIZE, self.check_innodb_buffer_pool_size)
        registry.register(actions.CHECK_MAX_CONNECTIONS, self.check_max_connections)
        registry.register(actions.CHECK_MEMORY_SHARE, self.check_memory_share)
        registry.register(actions.SET_PERFORMANCE_SCHEMA, self.set_performance_schema)
        registry.register(actions.SET_INNODB_BUFFER_POOL_SIZE, self.set_innodb_buffer_pool_size)
        registry.register(actions.SET_MAX_CONNECTIONS, self.set_max_connections)
        registry.register(actions.SET_MEMORY_SHARE, self.set_memory_share)
        registry.register(actions.GET_CONFIGURATIONS, self.get_configurations)
        registry.register(actions.PREPARE_CONFIGURATION_CHANGE, self.prepare_configuration_change)
        registry.register(actions.SET_CONFIGURATION, self.set_configuration)
        return registry

    def get_status(self, request: NoRequest) -> actions.DatabaseStatus:
        """Ready means the database server that Pilot runs for a production bench is reachable.
        An existing server, SQLite and a development bench are always ready."""
        from pilot.managers.database import MariaDBManager, PostgresManager

        config = self.config
        if not config.production.enabled or config.db_type == "sqlite":
            return actions.DatabaseStatus(is_ready=True)
        manager = (
            PostgresManager(config.postgres)
            if config.db_type == "postgres"
            else MariaDBManager(config.mariadb)
        )
        return actions.DatabaseStatus(is_ready=manager.config.existing or manager.is_reachable())

    def restart(self, request: NoRequest) -> None:
        DatabaseQuickActions(self.config).restart()

    def get_quick_actions(self, request: NoRequest) -> dict:
        return DatabaseQuickActions(self.config).capabilities()

    def check_restart(self, request: NoRequest) -> dict:
        return DatabaseQuickActions(self.config).require_restart()

    def check_performance_schema(self, request: NoRequest) -> dict:
        return DatabaseQuickActions(self.config).require_performance_schema()

    def check_innodb_buffer_pool_size(self, request: actions.InnoDBBufferPoolSize) -> dict:
        return DatabaseQuickActions(self.config).require_innodb_buffer_pool_size(request.size_megabytes)

    def check_max_connections(self, request: actions.MaxConnections) -> dict:
        return DatabaseQuickActions(self.config).require_max_connections(request.max_connections)

    def check_memory_share(self, request: actions.MemoryShare) -> dict:
        return DatabaseQuickActions(self.config).require_memory_share(request.memory_share)

    def set_performance_schema(
        self, request: actions.PerformanceSchemaState, report: ProgressReporter
    ) -> bool:
        """Report the restart as it starts and finishes, so the caller can show it as its own step."""

        def restart(run_restart: Callable[[], None]) -> None:
            report("restart_started")
            run_restart()
            report("restart_finished")

        return DatabaseQuickActions(self.config).set_performance_schema(
            request.is_enabled, restart_executor=restart
        )

    def set_innodb_buffer_pool_size(self, request: actions.InnoDBBufferPoolSize) -> bool:
        return DatabaseQuickActions(self.config).set_innodb_buffer_pool_size(request.size_megabytes)

    def set_max_connections(self, request: actions.MaxConnections) -> bool:
        return DatabaseQuickActions(self.config).set_max_connections(request.max_connections)

    def set_memory_share(self, request: actions.MemoryShare) -> None:
        DatabaseQuickActions(self.config).set_memory_share(request.memory_share, self.benches_root)

    def get_configurations(self, request: NoRequest) -> dict:
        return DatabaseConfigurations(self.config).snapshot()

    def prepare_configuration_change(
        self, request: actions.VariableAssignment
    ) -> DatabaseConfigurationChange:
        return DatabaseConfigurations(self.config).prepare_change(request.name, request.value)

    def set_configuration(self, request: actions.VariableAssignment) -> bool:
        return DatabaseConfigurations(self.config).set(request.name, request.value)
