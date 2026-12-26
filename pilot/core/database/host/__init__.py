from __future__ import annotations

from typing import TYPE_CHECKING

from pilot.core.database.host import actions
from pilot.core.peer import LocalPeer, Peer
from pilot.core.peer.action import NoRequest, ProgressReporter
from pilot.core.peer.wire import InvalidRequestError
from pilot.exceptions import DatabaseError

if TYPE_CHECKING:
    from datetime import datetime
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
    from pilot.core.database.configurations import DatabaseConfigurationChange
    from pilot.core.database.deadlocks import DeadlockReport
    from pilot.core.database.slow_log import SlowQueryReport


class DatabaseHost:
    """The host that runs a bench's database server. Every part of Pilot manages the server
    through this class, and each method is one named action on the host's peer."""

    def __init__(self, peer: Peer) -> None:
        self.peer = peer

    @classmethod
    def for_config(cls, config: BenchConfig, benches_root: Path) -> DatabaseHost:
        """The database host of a bench with this config, under this benches directory. The server
        runs on this host."""
        from pilot.core.database.host.handlers import DatabaseActionHandlers

        return cls(LocalPeer(DatabaseActionHandlers(config, benches_root).registry))

    @property
    def is_ready(self) -> bool:
        """Whether the database server is reachable."""
        return self.peer.call(actions.GET_STATUS, NoRequest()).is_ready

    @property
    def is_slow_log_enabled(self) -> bool:
        """Whether MariaDB writes the slow query log."""
        return self.peer.call(actions.GET_SLOW_LOG_STATUS, NoRequest()).is_enabled

    def restart(self) -> None:
        """Restart the database server and wait until it is healthy."""
        self.peer.call(actions.RESTART, NoRequest())

    def get_quick_actions(self) -> dict:
        """Which quick actions are available, and why not."""
        return self.peer.call(actions.GET_QUICK_ACTIONS, NoRequest())

    def check_restart(self) -> dict:
        """The restart capability; raise its reason when a restart is not available."""
        return self.peer.call(actions.CHECK_RESTART, NoRequest())

    def check_performance_schema(self) -> dict:
        """The Performance Schema capability; raise its reason when it cannot be changed."""
        return self.peer.call(actions.CHECK_PERFORMANCE_SCHEMA, NoRequest())

    def check_innodb_buffer_pool_size(self, size_megabytes: int) -> dict:
        """The buffer pool capability; raise when the size is invalid or cannot be changed."""
        return self.peer.call(
            actions.CHECK_INNODB_BUFFER_POOL_SIZE, actions.InnoDBBufferPoolSize(size_megabytes)
        )

    def check_max_connections(self, max_connections: int) -> dict:
        """The max_connections capability; raise when the value is invalid or cannot be changed."""
        return self.peer.call(actions.CHECK_MAX_CONNECTIONS, actions.MaxConnections(max_connections))

    def check_memory_share(self, memory_share: float) -> dict:
        """The configuration capability; raise when the memory share is invalid or cannot be changed."""
        return self.peer.call(actions.CHECK_MEMORY_SHARE, actions.MemoryShare(memory_share))

    def set_performance_schema(self, is_enabled: bool, on_progress: ProgressReporter | None = None) -> bool:
        """Turn the Performance Schema on or off; return whether it changed. A change restarts the
        server between restart_started and restart_finished, or restart_failed."""
        return self.peer.call(
            actions.SET_PERFORMANCE_SCHEMA, actions.PerformanceSchemaState(is_enabled), on_progress
        )

    def set_innodb_buffer_pool_size(self, size_megabytes: int) -> bool:
        """Set the InnoDB buffer pool size; return whether a restart is needed."""
        return self.peer.call(
            actions.SET_INNODB_BUFFER_POOL_SIZE, actions.InnoDBBufferPoolSize(size_megabytes)
        )

    def set_max_connections(self, max_connections: int) -> bool:
        """Set max_connections; return whether a restart is needed."""
        return self.peer.call(actions.SET_MAX_CONNECTIONS, actions.MaxConnections(max_connections))

    def set_memory_share(self, memory_share: float) -> None:
        """Save the database's share of host memory for every bench and size the server for it."""
        self.peer.call(actions.SET_MEMORY_SHARE, actions.MemoryShare(memory_share))

    def get_configurations(self) -> dict:
        """The server variables with their values and edit rules."""
        return self.peer.call(actions.GET_CONFIGURATIONS, NoRequest())

    def prepare_configuration_change(
        self, name: str, value: actions.VariableValue
    ) -> DatabaseConfigurationChange:
        """Validate a variable change and describe it, without applying it."""
        return self.peer.call(actions.PREPARE_CONFIGURATION_CHANGE, actions.VariableAssignment(name, value))

    def set_configuration(self, name: str, value: actions.VariableValue) -> bool:
        """Set a server variable; return whether a restart is needed."""
        return self.peer.call(actions.SET_CONFIGURATION, actions.VariableAssignment(name, value))

    def get_diagnostics(self) -> actions.DatabaseDiagnostics:
        """Open connections, lock waits, the binary log and the Performance Schema state."""
        return self.peer.call(actions.GET_DIAGNOSTICS, NoRequest())

    def get_processes(self, database: str | None = None) -> list[DatabaseProcess]:
        """The connections to one database, or to the whole server."""
        return self.peer.call(actions.GET_PROCESSES, actions.DatabaseScope(database))

    def kill_process(self, process_id: int) -> None:
        """Drop a connection and roll back what it was running."""
        self.peer.call(actions.KILL_PROCESS, actions.ProcessId(process_id))

    def get_lock_wait_rows(self, database: str | None = None) -> list[LockWaitRow]:
        """The lock waits in one database, or in the whole server."""
        return self.peer.call(actions.GET_LOCK_WAIT_ROWS, actions.DatabaseScope(database))

    def get_deadlocks(
        self, database: str | None = None, since: datetime | None = None, until: datetime | None = None
    ) -> DeadlockReport:
        """The recent deadlocks in one database, or in the whole server, between two moments."""
        request = actions.DeadlockFilter(
            database, since.isoformat() if since else None, until.isoformat() if until else None
        )
        return self.peer.call(actions.GET_DEADLOCKS, request)

    def get_slow_queries(self, database: str | None = None) -> SlowQueryReport:
        """The slow query report for one database, or for the whole server."""
        return self.peer.call(actions.GET_SLOW_QUERIES, actions.DatabaseScope(database))

    def get_performance_section(
        self, kind: actions.PerformanceSectionKind, database: str | None, limit: int, offset: int
    ) -> PerformanceSection:
        """One page of a performance report section, for one database or the whole server."""
        page = actions.PerformanceSectionPage(kind, database, limit, offset)
        return self.peer.call(actions.GET_PERFORMANCE_SECTION, page)

    def get_size(self) -> DatabaseSize:
        """The size of every database on the server."""
        return self.peer.call(actions.GET_SIZE, NoRequest())

    def get_free_disk_bytes(self) -> int | None:
        """Free space on the data directory's disk, or None when it cannot be measured."""
        return self.peer.call(actions.GET_FREE_DISK_BYTES, NoRequest())

    def get_binlog_files(self) -> list[BinlogFile]:
        """The binary log files; empty when the binary log is off."""
        return self.peer.call(actions.GET_BINLOG_FILES, NoRequest())

    def purge_binlogs(self, up_to: str) -> None:
        """Purge the binary logs before a file and keep that file. A name that no binary log can
        have is unknown, as the server would answer."""
        try:
            self.peer.call(actions.PURGE_BINLOGS, actions.BinlogPurge(up_to))
        except InvalidRequestError as error:
            raise DatabaseError(f"Unknown binlog file: {up_to}") from error

    def get_storage_components(self) -> list[StorageComponent]:
        """The disk use of the server's own files, such as its logs."""
        return self.peer.call(actions.GET_STORAGE_COMPONENTS, NoRequest())

    def get_schema_sizes(self) -> dict[str, int]:
        """The bytes each database holds on disk, by database name."""
        return self.peer.call(actions.GET_SCHEMA_SIZES, NoRequest())

    def get_data_directory(self) -> str | None:
        """The server's data directory, or None when the server is not on this host."""
        return self.peer.call(actions.GET_DATA_DIRECTORY, NoRequest())

    def get_metrics(self) -> actions.DatabaseMetrics:
        """The MariaDB global status and the global variables the monitor samples."""
        return self.peer.call(actions.GET_METRICS, NoRequest())
