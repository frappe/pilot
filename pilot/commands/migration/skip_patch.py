from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, ClassVar

from pilot.commands import Arg
from pilot.commands.migration.base import MigrationActionCommand


@dataclass(kw_only=True)
class SkipPatchMigrationCommand(MigrationActionCommand):
    name: ClassVar[str] = "skip-patch"
    help: ClassVar[str] = "Mark the failing patch as done on the failed site, then continue the migration."

    patch: Annotated[str, Arg(help="The failing patch, as 'pilot migration status' shows it.")]
    site: Annotated[str | None, Arg(help="Act only while this is the failed site.")] = None

    def run(self) -> None:
        """Queue the skip and follow the migration."""
        self.run_action(
            lambda operation: operation.queue_bypass_patch(self.patch, self.site or operation.failed_site), expected_state="completed"
        )
