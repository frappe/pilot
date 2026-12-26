from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, TypeVar

from pilot.core.database import make_database
from pilot.core.database.configurations import DatabaseConfigurationChange, DatabaseConfigurations
from pilot.core.database.engines import MariaDB
from pilot.core.database.host import actions
from pilot.core.database.quick_actions import DatabaseQuickActions
from pilot.core.peer.action import ActionRegistry, NoRequest, ProgressReporter

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pilot.config import BenchConfig
    from pilot.core.database.base import (
        BinlogFile,
        DatabaseProcess,
        DatabaseSize,
        LockWaitRow,
        PerformanceSection,
        StorageComponent,
    )
    from pilot.core.database.deadlocks import DeadlockReport
    from pilot.core.database.slow_log import SlowQueryReport

Value = TypeVar("Value")


class DatabaseActionHandlers:
    """Runs the database actions. It runs on the host that runs the database server, so it is the
    only caller of the admin engine and the database managers that the rest of Pilot reaches
    through DatabaseHost."""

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
        registry.register(actions.GET_DIAGNOSTICS, self.get_diagnostics)
        registry.register(actions.GET_PROCESSES, self.get_processes)
        registry.register(actions.KILL_PROCESS, self.kill_process)
        registry.register(actions.GET_LOCK_WAIT_ROWS, self.get_lock_wait_rows)
        registry.register(actions.GET_DEADLOCKS, self.get_deadlocks)
        registry.register(actions.GET_SLOW_QUERIES, self.get_slow_queries)
        registry.register(actions.GET_PERFORMANCE_SECTION, self.get_performance_section)
        registry.register(actions.GET_SIZE, self.get_size)
        registry.register(actions.GET_FREE_DISK_BYTES, self.get_free_disk_bytes)
        registry.register(actions.GET_BINLOG_FILES, self.get_binlog_files)
        registry.register(actions.PURGE_BINLOGS, self.purge_binlogs)
        registry.register(actions.GET_STORAGE_COMPONENTS, self.get_storage_components)
        registry.register(actions.GET_SCHEMA_SIZES, self.get_schema_sizes)
        registry.register(actions.GET_DATA_DIRECTORY, self.get_data_directory)
        registry.register(actions.GET_METRICS, self.get_metrics)
        registry.register(actions.GET_SLOW_LOG_STATUS, self.get_slow_log_status)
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
        """Report the restart as it starts and ends, so the caller can show it as its own step."""

        def restart(run_restart: Callable[[], None]) -> None:
            report("restart_started")
            try:
                run_restart()
            except Exception:
                report("restart_failed")
                raise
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

    def get_diagnostics(self, request: NoRequest) -> actions.DatabaseDiagnostics:
        """A section the engine has no concept of stays empty, so it does not fail the summary."""
        database = make_database(self.config)
        binlog = get_if_supported(database.get_binlog_status)
        return actions.DatabaseDiagnostics(
            active_connections=database.get_active_connections(),
            lock_waits=database.get_lock_waits(),
            binlog=binlog,
            performance_schema_enabled=get_if_supported(lambda: database.is_performance_schema_enabled)
            or False,
        )

    def get_processes(self, request: actions.DatabaseScope) -> list[DatabaseProcess]:
        return make_database(self.config).get_process_list(request.database or "")

    def kill_process(self, request: actions.ProcessId) -> None:
        make_database(self.config).kill_process(request.process_id)

    def get_lock_wait_rows(self, request: actions.DatabaseScope) -> list[LockWaitRow]:
        return make_database(self.config).get_lock_wait_rows(request.database or "")

    def get_deadlocks(self, request: actions.DeadlockFilter) -> DeadlockReport:
        since = datetime.fromisoformat(request.since) if request.since else None
        until = datetime.fromisoformat(request.until) if request.until else None
        return make_database(self.config).get_deadlocks(request.database or "", since=since, until=until)

    def get_slow_queries(self, request: actions.DatabaseScope) -> SlowQueryReport:
        return make_database(self.config).get_slow_queries(request.database or "")

    def get_performance_section(self, request: actions.PerformanceSectionPage) -> PerformanceSection:
        database = make_database(self.config)
        read = {
            actions.PerformanceSectionKind.TIME_CONSUMING_QUERIES: database.get_time_consuming_queries,
            actions.PerformanceSectionKind.FULL_TABLE_SCAN_QUERIES: database.get_full_table_scan_queries,
            actions.PerformanceSectionKind.UNUSED_INDEXES: database.get_unused_indexes,
            actions.PerformanceSectionKind.REDUNDANT_INDEXES: database.get_redundant_indexes,
        }[request.kind]
        return read(request.database or "", request.limit, request.offset)

    def get_size(self, request: NoRequest) -> DatabaseSize:
        return make_database(self.config).get_database_size()

    def get_free_disk_bytes(self, request: NoRequest) -> int | None:
        return make_database(self.config).get_free_disk_bytes()

    def get_binlog_files(self, request: NoRequest) -> list[BinlogFile]:
        return make_database(self.config).get_binlog_files()

    def purge_binlogs(self, request: actions.BinlogPurge) -> None:
        make_database(self.config).purge_binlogs(request.up_to)

    def get_storage_components(self, request: NoRequest) -> list[StorageComponent]:
        return make_database(self.config).get_storage_components()

    def get_schema_sizes(self, request: NoRequest) -> dict[str, int]:
        return make_database(self.config).get_schema_sizes()

    def get_data_directory(self, request: NoRequest) -> str | None:
        return make_database(self.config).get_data_directory()

    def get_metrics(self, request: NoRequest) -> actions.DatabaseMetrics:
        database = make_database(self.config)
        if not isinstance(database, MariaDB):
            raise NotImplementedError("Only MariaDB reports these metrics.")
        status = database.get_global_status()
        variables = database.get_global_variables()
        return actions.DatabaseMetrics(
            status=status,
            innodb_buffer_pool_size=variables.get("innodb_buffer_pool_size"),
            max_connections=variables.get("max_connections"),
        )

    def get_slow_log_status(self, request: NoRequest) -> actions.SlowLogStatus:
        database = make_database(self.config)
        return actions.SlowLogStatus(
            is_enabled=isinstance(database, MariaDB) and database.is_slow_log_enabled()
        )


def get_if_supported(read: Callable[[], Value]) -> Value | None:
    """The value, or None when the engine has no such section."""
    try:
        return read()
    except NotImplementedError:
        return None
