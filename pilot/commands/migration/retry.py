from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from pilot.commands.migration.base import MigrationCommand


@dataclass(kw_only=True)
class RetryMigrationCommand(MigrationCommand):
    name: ClassVar[str] = "retry"
    help: ClassVar[str] = "Run the failed step of the paused migration again."

    def run(self) -> None:
        """Queue the retry and follow the migration."""
        operation = self.current_operation
        operation.queue_retry()
        self.follow(operation.id, expected_state="completed")
