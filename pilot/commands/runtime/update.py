from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Annotated, ClassVar

from pilot.commands import Arg, Command
from pilot.exceptions import BenchError

POLL_INTERVAL_SECONDS = 2


@dataclass(kw_only=True)
class UpdateCommand(Command):
    name: ClassVar[str] = "update"
    help: ClassVar[str] = "Update apps and migrate sites, the same way as the Admin's update."
    supports_all_benches: ClassVar[bool] = True

    apps: Annotated[
        list[str] | None, Arg(help="Apps to update. Updates every app with a pending update when omitted.")
    ] = None
    disable_safeguards: Annotated[
        bool, Arg(help="Skip the backup taken first, so a failed update cannot be reverted.")
    ] = False

    def run(self) -> None:
        """Start an update migration and follow it to the end."""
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
        self.follow(operation.id)

    def ensure_no_unresolved_migration(self) -> None:
        """Refuse to start while an earlier migration is unresolved."""
        if current := self.bench.migrations.current():
            raise BenchError(
                f"Migration {current.id} is '{current.state.label}'. Resolve it in the Admin first."
            )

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

    def follow(self, operation_id: str) -> None:
        """Print each state change until the update finishes or needs attention."""
        label = ""
        while True:
            operation = self.bench.migrations.get(operation_id)
            if operation.state.label != label:
                label = operation.state.label
                self.report(label)
            if operation.is_resolved or (operation.state.is_failure and self.is_still_failed(operation_id)):
                break
            time.sleep(POLL_INTERVAL_SECONDS)
        if operation.state != "completed":
            raise BenchError(f"Update {operation_id} ended as '{label}'. Open the Admin to review it.")

    def is_still_failed(self, operation_id: str) -> bool:
        """A failed app update passes through a failure state on its way to an automatic revert."""
        time.sleep(POLL_INTERVAL_SECONDS)
        return self.bench.migrations.get(operation_id).state.is_failure
