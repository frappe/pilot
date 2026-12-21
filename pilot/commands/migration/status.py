from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from pilot.commands.migration.base import MigrationCommand


@dataclass(kw_only=True)
class MigrationStatusCommand(MigrationCommand):
    name: ClassVar[str] = "status"
    help: ClassVar[str] = "Show the unresolved update or site migration and how to resolve it."

    def run(self) -> None:
        """Print the unresolved migration."""
        operation = self.bench.migrations.current()
        if operation is None:
            self.report("No migration is in progress.")
            return
        for line in self.describe(operation):
            self.report(line)
