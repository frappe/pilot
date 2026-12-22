from __future__ import annotations

from typing import TYPE_CHECKING

from pilot.core.database.host import actions
from pilot.core.peer import LocalPeer, Peer
from pilot.core.peer.action import NoRequest, ProgressReporter

if TYPE_CHECKING:
    from pathlib import Path

    from pilot.config import BenchConfig
    from pilot.core.database.configurations import DatabaseConfigurationChange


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
        server between restart_started and restart_finished."""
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
