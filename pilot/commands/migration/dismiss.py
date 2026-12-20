from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from pilot.commands.migration.base import MigrationCommand


@dataclass(kw_only=True)
class DismissMigrationCommand(MigrationCommand):
    name: ClassVar[str] = "dismiss"
    help: ClassVar[str] = (
        "Close the paused migration without recovering it. Code and data stay as they are; "
        "sites leave maintenance."
    )

    def run(self) -> None:
        """Queue the dismiss and follow it."""
        operation = self.current_operation
        operation.queue_dismiss()
        self.follow(operation.id, expected_state="dismissed")
