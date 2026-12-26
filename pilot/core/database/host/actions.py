from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Annotated

from pilot.core.database.base import (
    BinlogFile,
    BinlogStatus,
    DatabaseProcess,
    DatabaseSize,
    LockWaitRow,
    LockWaitStatus,
    PerformanceSection,
    StorageComponent,
)
from pilot.core.database.configurations import DatabaseConfigurationChange
from pilot.core.database.deadlocks import DeadlockReport
from pilot.core.database.slow_log import SlowQueryReport
from pilot.core.peer.action import Action, NoRequest
from pilot.core.peer.wire import Pattern, Range

# Structural bounds only: the handlers check the real ranges, so their messages reach the caller.
WholeNumber = Annotated[int, Range(-(2**63), 2**63 - 1)]
Number = Annotated[float, Range(-1e9, 1e9)]
VariableName = Annotated[str, Pattern(r"[A-Za-z][A-Za-z0-9_]*", 64)]
VariableText = Annotated[str, Pattern(r"[^\x00-\x1f\x7f]*", 256)]
VariableValue = bool | WholeNumber | Number | VariableText | None
# Any name a MariaDB or PostgreSQL database can have; the engines bind or compare it, never format it.
DatabaseName = Annotated[str, Pattern(r"[^\x00-\x1f\x7f]+", 64)]
# MariaDB's signed and unsigned 64-bit range, so the server answers any other number itself.
ServerNumber = Annotated[int, Range(-(2**63), 2**64 - 1)]
# A time with its offset as datetime.isoformat() writes it, so both sides compare the same moment.
Moment = Annotated[
    str,
    Pattern(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{6})?"
        r"[+-][0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]{6})?)?",
        42,
    ),
]
BinlogFileName = Annotated[str, Pattern(r"[A-Za-z0-9_.-]+", 255)]


@dataclass
class DatabaseStatus:
    is_ready: bool


@dataclass
class DatabaseDiagnostics:
    """`binlog` is None for an engine without a binary log."""

    active_connections: int
    lock_waits: LockWaitStatus
    binlog: BinlogStatus | None
    performance_schema_enabled: bool


@dataclass
class DatabaseMetrics:
    """The MariaDB global status, and the global variables the monitor samples."""

    status: dict[str, str]
    innodb_buffer_pool_size: str | None
    max_connections: str | None


@dataclass
class SlowLogStatus:
    is_enabled: bool


@dataclass(frozen=True)
class DatabaseScope:
    """One database, or the whole server when it is None."""

    database: DatabaseName | None


@dataclass(frozen=True)
class ProcessId:
    process_id: ServerNumber


@dataclass(frozen=True)
class DeadlockFilter:
    database: DatabaseName | None
    since: Moment | None
    until: Moment | None


class PerformanceSectionKind(Enum):
    TIME_CONSUMING_QUERIES = "time_consuming_queries"
    FULL_TABLE_SCAN_QUERIES = "full_table_scan_queries"
    UNUSED_INDEXES = "unused_indexes"
    REDUNDANT_INDEXES = "redundant_indexes"


@dataclass(frozen=True)
class PerformanceSectionPage:
    kind: PerformanceSectionKind
    database: DatabaseName | None
    limit: ServerNumber
    offset: ServerNumber


@dataclass(frozen=True)
class BinlogPurge:
    """The first binary log to keep."""

    up_to: BinlogFileName


@dataclass(frozen=True)
class PerformanceSchemaState:
    is_enabled: bool


@dataclass(frozen=True)
class InnoDBBufferPoolSize:
    size_megabytes: WholeNumber


@dataclass(frozen=True)
class MaxConnections:
    max_connections: WholeNumber


@dataclass(frozen=True)
class MemoryShare:
    memory_share: Number


@dataclass(frozen=True)
class VariableAssignment:
    name: VariableName
    value: VariableValue


GET_STATUS = Action[NoRequest, DatabaseStatus](
    name="database.get_status", request=NoRequest, response=DatabaseStatus
)
RESTART = Action[NoRequest, None](name="database.restart", request=NoRequest, response=None)
GET_QUICK_ACTIONS = Action[NoRequest, dict](
    name="database.get_quick_actions", request=NoRequest, response=dict
)
CHECK_RESTART = Action[NoRequest, dict](name="database.check_restart", request=NoRequest, response=dict)
CHECK_PERFORMANCE_SCHEMA = Action[NoRequest, dict](
    name="database.check_performance_schema", request=NoRequest, response=dict
)
CHECK_INNODB_BUFFER_POOL_SIZE = Action[InnoDBBufferPoolSize, dict](
    name="database.check_innodb_buffer_pool_size", request=InnoDBBufferPoolSize, response=dict
)
CHECK_MAX_CONNECTIONS = Action[MaxConnections, dict](
    name="database.check_max_connections", request=MaxConnections, response=dict
)
CHECK_MEMORY_SHARE = Action[MemoryShare, dict](
    name="database.check_memory_share", request=MemoryShare, response=dict
)
SET_PERFORMANCE_SCHEMA = Action[PerformanceSchemaState, bool](
    name="database.set_performance_schema",
    request=PerformanceSchemaState,
    response=bool,
    progress=("restart_started", "restart_failed", "restart_finished"),
)
SET_INNODB_BUFFER_POOL_SIZE = Action[InnoDBBufferPoolSize, bool](
    name="database.set_innodb_buffer_pool_size", request=InnoDBBufferPoolSize, response=bool
)
SET_MAX_CONNECTIONS = Action[MaxConnections, bool](
    name="database.set_max_connections", request=MaxConnections, response=bool
)
SET_MEMORY_SHARE = Action[MemoryShare, None](
    name="database.set_memory_share", request=MemoryShare, response=None
)
GET_CONFIGURATIONS = Action[NoRequest, dict](
    name="database.get_configurations", request=NoRequest, response=dict
)
PREPARE_CONFIGURATION_CHANGE = Action[VariableAssignment, DatabaseConfigurationChange](
    name="database.prepare_configuration_change",
    request=VariableAssignment,
    response=DatabaseConfigurationChange,
)
SET_CONFIGURATION = Action[VariableAssignment, bool](
    name="database.set_configuration", request=VariableAssignment, response=bool
)
GET_DIAGNOSTICS = Action[NoRequest, DatabaseDiagnostics](
    name="database.get_diagnostics", request=NoRequest, response=DatabaseDiagnostics
)
GET_PROCESSES = Action[DatabaseScope, list[DatabaseProcess]](
    name="database.get_processes", request=DatabaseScope, response=list[DatabaseProcess]
)
KILL_PROCESS = Action[ProcessId, None](name="database.kill_process", request=ProcessId, response=None)
GET_LOCK_WAIT_ROWS = Action[DatabaseScope, list[LockWaitRow]](
    name="database.get_lock_wait_rows", request=DatabaseScope, response=list[LockWaitRow]
)
GET_DEADLOCKS = Action[DeadlockFilter, DeadlockReport](
    name="database.get_deadlocks", request=DeadlockFilter, response=DeadlockReport
)
GET_SLOW_QUERIES = Action[DatabaseScope, SlowQueryReport](
    name="database.get_slow_queries", request=DatabaseScope, response=SlowQueryReport
)
GET_PERFORMANCE_SECTION = Action[PerformanceSectionPage, PerformanceSection](
    name="database.get_performance_section", request=PerformanceSectionPage, response=PerformanceSection
)
GET_SIZE = Action[NoRequest, DatabaseSize](name="database.get_size", request=NoRequest, response=DatabaseSize)
GET_FREE_DISK_BYTES = Action[NoRequest, int | None](
    name="database.get_free_disk_bytes", request=NoRequest, response=int | None
)
GET_BINLOG_FILES = Action[NoRequest, list[BinlogFile]](
    name="database.get_binlog_files", request=NoRequest, response=list[BinlogFile]
)
PURGE_BINLOGS = Action[BinlogPurge, None](name="database.purge_binlogs", request=BinlogPurge, response=None)
GET_STORAGE_COMPONENTS = Action[NoRequest, list[StorageComponent]](
    name="database.get_storage_components", request=NoRequest, response=list[StorageComponent]
)
GET_SCHEMA_SIZES = Action[NoRequest, dict[str, int]](
    name="database.get_schema_sizes", request=NoRequest, response=dict[str, int]
)
GET_DATA_DIRECTORY = Action[NoRequest, str | None](
    name="database.get_data_directory", request=NoRequest, response=str | None
)
GET_METRICS = Action[NoRequest, DatabaseMetrics](
    name="database.get_metrics", request=NoRequest, response=DatabaseMetrics
)
GET_SLOW_LOG_STATUS = Action[NoRequest, SlowLogStatus](
    name="database.get_slow_log_status", request=NoRequest, response=SlowLogStatus
)
