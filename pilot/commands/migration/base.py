from __future__ import annotations

from collections.abc import Callable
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

    def ensure_task_worker_can_run(self) -> None:
        """Refuse to queue work that nothing would run."""
        from pilot.managers.processes.local import ProcessManager
        from pilot.managers.task import TaskWorkerControl

        if TaskWorkerControl(self.bench.path).is_stopped:
            raise BenchError("The task worker is stopped. Run 'pilot tasks start' first.")
        # A production Admin starts when a task is queued; a development one must already run.
        if (
            not self.bench.config.production.enabled
            and not ProcessManager.detect_running(self.bench).is_admin_running()
        ):
            raise BenchError("The Admin is not running. Run 'pilot start' first.")

    def run_action(self, queue: Callable[[MigrationOperation], str], expected_state: str) -> None:
        """Queue a recovery action on the unresolved migration and follow it."""
        self.ensure_task_worker_can_run()
        operation = self.current_operation
        task_id = queue(operation)
        self.follow(operation.id, expected_state, task_id)

    def follow(self, operation_id: str, expected_state: str, task_id: str | None = None) -> None:
        """Print each state change; raise unless the migration ends in `expected_state`."""
        operation = self.bench.migrations.follow(operation_id, on_progress=self.report)
        if operation.state != expected_state:
            raise BenchError("\n".join(self.describe(operation, task_id)))

    def describe(self, operation: MigrationOperation, task_id: str | None = None) -> list[str]:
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
        lines += self.describe_failed_task(operation, task_id)
        lines += [
            f"Next: {self.get_action_command(operation, action)}" for action in operation.available_actions
        ]
        return lines

    def describe_failed_task(self, operation: MigrationOperation, task_id: str | None) -> list[str]:
        """The end and last output of an action task that failed before it moved the migration on."""
        from pilot.internal.tasks.models import TaskStatus
        from pilot.managers.task import TaskReader

        status = operation.get_task_status(task_id) if task_id else None
        if status not in (TaskStatus.FAILED, TaskStatus.KILLED):
            return []
        output = TaskReader(self.bench.path).read_output(task_id, lines=5)
        return [f"Action task {task_id} {status.value}:", *(f"  {line}" for line in output)]

    def get_action_command(self, operation: MigrationOperation, action: str) -> str:
        """The CLI command that runs a recovery action on this bench."""
        patch = f" {operation.diagnosis['patch']}" if action == "skip-patch" else ""
        return f"pilot -b {self.bench.config.name} migration {action}{patch}"
