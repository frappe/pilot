from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from pilot.core.database.configurations import DatabaseConfigurationChange
from pilot.core.peer.action import Action, NoRequest
from pilot.core.peer.wire import Pattern, Range

# Structural bounds only: the handlers check the real ranges, so their messages reach the caller.
WholeNumber = Annotated[int, Range(-(2**63), 2**63 - 1)]
Number = Annotated[float, Range(-1e9, 1e9)]
VariableName = Annotated[str, Pattern(r"[A-Za-z][A-Za-z0-9_]*", 64)]
VariableText = Annotated[str, Pattern(r"[^\x00-\x1f\x7f]*", 256)]
VariableValue = bool | WholeNumber | Number | VariableText | None


@dataclass
class DatabaseStatus:
    is_ready: bool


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
    progress=("restart_started", "restart_finished"),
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
