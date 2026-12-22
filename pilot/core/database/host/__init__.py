from __future__ import annotations

from typing import TYPE_CHECKING

from pilot.core.database.host import actions
from pilot.core.peer import LocalPeer, Peer
from pilot.core.peer.action import NoRequest

if TYPE_CHECKING:
    from pilot.config import BenchConfig


class DatabaseHost:
    """The host that runs a bench's database server. Every part of Pilot manages the server
    through this class, and each method is one named action on the host's peer."""

    def __init__(self, peer: Peer) -> None:
        self.peer = peer

    @classmethod
    def for_config(cls, config: BenchConfig) -> DatabaseHost:
        """The database host of a bench with this config. The server runs on this host."""
        from pilot.core.database.host.handlers import DatabaseActionHandlers

        return cls(LocalPeer(DatabaseActionHandlers(config).registry))

    @property
    def is_ready(self) -> bool:
        """Whether the database server is reachable."""
        return self.peer.call(actions.GET_STATUS, NoRequest()).is_ready

    def restart(self) -> None:
        """Restart the database server and wait until it is healthy."""
        self.peer.call(actions.RESTART, NoRequest())
