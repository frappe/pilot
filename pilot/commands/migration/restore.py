from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from pilot.commands.migration.base import MigrationActionCommand


@dataclass(kw_only=True)
class RestoreMigrationCommand(MigrationActionCommand):
    name: ClassVar[str] = "restore"
    help: ClassVar[str] = "Return the apps and sites of the paused migration to their state before it."

    def run(self) -> None:
        """Queue the restore and follow it."""
        self.run_action(lambda operation: operation.queue_restore(), expected_state="reverted")
