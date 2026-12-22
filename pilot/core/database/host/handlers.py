from __future__ import annotations

from typing import TYPE_CHECKING

from pilot.core.database.host import actions
from pilot.core.database.quick_actions import DatabaseQuickActions
from pilot.core.peer.action import ActionRegistry, NoRequest

if TYPE_CHECKING:
    from pilot.config import BenchConfig


class DatabaseActionHandlers:
    """Runs the database actions. It runs on the host that runs the database server, so it is the
    only caller of the database managers that the rest of Pilot reaches through DatabaseHost."""

    def __init__(self, config: BenchConfig) -> None:
        self.config = config

    @property
    def registry(self) -> ActionRegistry:
        """The database actions this host serves."""
        registry = ActionRegistry()
        registry.register(actions.GET_STATUS, self.get_status)
        registry.register(actions.RESTART, self.restart)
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
