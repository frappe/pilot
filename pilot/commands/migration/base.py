from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from pilot.commands import Command
from pilot.exceptions import BenchError

if TYPE_CHECKING:
    from pilot.core.bench.migration.operation import MigrationOperation


@dataclass(kw_only=True)
class MigrationCommand(Command):
    """A command that acts on the bench's update or site migration."""

    group: ClassVar[str | None] = "migration"

    @property
    def current_operation(self) -> MigrationOperation:
        """The unresolved migration; raise when there is none."""
        operation = self.bench.migrations.current()
        if operation is None:
            raise BenchError("No migration is in progress.")
        return operation

    def follow(self, operation_id: str, expected_state: str) -> None:
        """Print each state change; raise unless the migration ends in `expected_state`."""
        operation = self.bench.migrations.follow(operation_id, on_progress=self.report)
        if operation.state != expected_state:
            raise BenchError("\n".join(self.describe(operation)))

    def describe(self, operation: MigrationOperation) -> list[str]:
        """The migration's state, failure details and the commands that can resolve it."""
        diagnosis = operation.diagnosis or {}
        lines = [f"Migration {operation.id} ({operation.kind}) is '{operation.state.label}'."]
        details = {
            "Failed site": operation.failed_site,
            "Failing patch": diagnosis.get("patch"),
            "Error": diagnosis.get("message"),
            "Running": (operation.pending_action or {}).get("role"),
        }
        lines += [f"{label}: {value}" for label, value in details.items() if value]
        lines += [
            f"Next: {self.get_action_command(operation, action)}" for action in operation.available_actions
        ]
        return lines

    def get_action_command(self, operation: MigrationOperation, action: str) -> str:
        """The CLI command that runs a recovery action on this bench."""
        patch = f" {operation.diagnosis['patch']}" if action == "skip-patch" else ""
        return f"pilot -b {self.bench.config.name} migration {action}{patch}"
