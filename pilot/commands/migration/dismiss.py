from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from pilot.commands.migration.base import MigrationActionCommand


@dataclass(kw_only=True)
class DismissMigrationCommand(MigrationActionCommand):
    name: ClassVar[str] = "dismiss"
    help: ClassVar[str] = (
        "Close the paused migration without recovering it. Code and data stay as they are; "
        "sites leave maintenance."
    )

    def run(self) -> None:
        """Queue the dismiss and follow it."""
        self.run_action(lambda operation: operation.queue_dismiss(), expected_state="dismissed")
