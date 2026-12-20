from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, ClassVar

from pilot.commands import Arg
from pilot.commands.migration.base import MigrationCommand


@dataclass(kw_only=True)
class SkipPatchMigrationCommand(MigrationCommand):
    name: ClassVar[str] = "skip-patch"
    help: ClassVar[str] = "Mark the failing patch as done on the failed site, then continue the migration."

    patch: Annotated[str, Arg(help="The failing patch, as 'pilot migration status' shows it.")]

    def run(self) -> None:
        """Queue the skip and follow the migration."""
        self.run_action(
            lambda operation: operation.queue_bypass_patch(self.patch), expected_state="completed"
        )
