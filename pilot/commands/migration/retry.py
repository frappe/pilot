from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from pilot.commands.migration.base import MigrationActionCommand


@dataclass(kw_only=True)
class RetryMigrationCommand(MigrationActionCommand):
    name: ClassVar[str] = "retry"
    help: ClassVar[str] = "Run the failed step of the paused migration again."

    def run(self) -> None:
        """Queue the retry and follow the migration."""
        self.run_action(lambda operation: operation.queue_retry(), expected_state="completed")
