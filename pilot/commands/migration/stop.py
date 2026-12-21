from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from pilot.commands.migration.base import MigrationActionCommand


@dataclass(kw_only=True)
class StopMigrationCommand(MigrationActionCommand):
    name: ClassVar[str] = "stop"
    help: ClassVar[str] = "Stop the migration while it takes backups, before it changes any code or site."

    def run(self) -> None:
        """Request the stop and follow it."""
        operation = self.current_operation
        operation.stop()
        self.follow(operation.id, expected_state="stopped")
