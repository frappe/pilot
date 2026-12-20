from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, ClassVar

from pilot.commands import Arg
from pilot.commands.migration.base import MigrationCommand
from pilot.exceptions import BenchError

if TYPE_CHECKING:
    from pilot.core.bench.migration.operation import MigrationOperation

QUEUE_ACTIONS = {
    "retry": lambda operation: operation.queue_retry(),
    "skip-patch": lambda operation: operation.queue_bypass_patch(operation.diagnosis["patch"]),
    "restore": lambda operation: operation.queue_restore(),
    "dismiss": lambda operation: operation.queue_dismiss(),
}


@dataclass(kw_only=True)
class UpdateCommand(MigrationCommand):
    name: ClassVar[str] = "update"
    group: ClassVar[str | None] = None
    help: ClassVar[str] = "Update apps and migrate sites, the same way as the Admin's update."
    supports_all_benches: ClassVar[bool] = True

    apps: Annotated[
        list[str] | None, Arg(help="Apps to update. Updates every app with a pending update when omitted.")
    ] = None
    disable_safeguards: Annotated[
        bool, Arg(help="Skip the backup taken first, so a failed update cannot be reverted.")
    ] = False
    interactive: Annotated[
        bool, Arg(help="When the update stops for a decision, ask what to do instead of exiting.")
    ] = False

    def run(self) -> None:
        """Start an update migration and follow it to the end."""
        if self.interactive and not sys.stdin.isatty():
            raise BenchError("--interactive needs a terminal.")
        self.ensure_no_unresolved_migration()
        self.ensure_task_worker_can_run()
        apps = self.get_apps_to_update()
        if not apps:
            self.report("Bench is up to date.")
            return
        operation = self.bench.migrations.create_update(apps, with_safeguards=not self.disable_safeguards)
        operation.begin()
        self.report(f"Started update {operation.id} for {', '.join(sorted(apps))}.")
        self.report("Press Ctrl+C to stop following. The update keeps running.")
        if self.interactive:
            self.follow_and_ask(operation.id)
        else:
            self.follow(operation.id, expected_state="completed")

    def ensure_no_unresolved_migration(self) -> None:
        """Refuse to start while an earlier migration is unresolved."""
        if current := self.bench.migrations.current():
            raise BenchError("\n".join(self.describe(current)))

    def ensure_task_worker_can_run(self) -> None:
        """Refuse to start when nothing would run the queued update."""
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

    def get_apps_to_update(self) -> set[str]:
        """The selected apps, or every app with a pending update. Like the Admin, only those can be selected."""
        self.report("Checking for app updates...")
        pending = {app.config.name for app in self.bench.apps() if app.has_update}
        if self.apps is None:
            return pending
        if not self.apps:
            raise BenchError("Name at least one app after --apps.")
        if not_pending := set(self.apps) - pending:
            raise BenchError(f"No pending update for: {', '.join(sorted(not_pending))}.")
        return set(self.apps)

    def follow_and_ask(self, operation_id: str) -> None:
        """Follow the update, and ask for a recovery action each time it stops for a decision."""
        while not (
            operation := self.bench.migrations.follow(operation_id, on_progress=self.report)
        ).is_resolved:
            QUEUE_ACTIONS[self.ask_action(operation)](operation)
        if operation.state != "completed":
            raise BenchError(f"Update {operation_id} ended as '{operation.state.label}'.")

    def ask_action(self, operation: MigrationOperation) -> str:
        """Show the failure and return the action the user picks; raise when they quit."""
        for line in self.describe(operation):
            self.report(line)
        actions = operation.available_actions
        prompt = " / ".join(f"[{index}] {action}" for index, action in enumerate(actions, 1))
        while True:
            answer = input(f"What next? {prompt} / [q] quit: ").strip().lower()
            if answer == "q":
                raise BenchError(f"Left update {operation.id} paused.")
            if answer.isdigit() and 1 <= int(answer) <= len(actions):
                return actions[int(answer) - 1]
