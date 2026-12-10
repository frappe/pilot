from __future__ import annotations

import time
from dataclasses import dataclass, field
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
        list[str], Arg(help="Apps to update. Updates every app with a pending update when omitted.")
    ] = field(default_factory=list)
    disable_safeguards: Annotated[
        bool, Arg(help="Skip the backup taken first, so a failed update cannot be reverted.")
    ] = False

    def run(self) -> None:
        """Start an update migration and follow it to the end."""
        apps = self.apps or [app.config.name for app in self.bench.apps() if app.is_cloned and app.has_update]
        if not apps:
            self.report("Bench is up to date.")
            return
        operation = self.bench.migrations.create_update(
            set(apps), with_safeguards=not self.disable_safeguards
        )
        operation.begin()
        self.report(f"Started update {operation.id} for {', '.join(sorted(apps))}.")
        self.report("Press Ctrl+C to stop following. The update keeps running.")
        self.follow(operation.id)

    def follow(self, operation_id: str) -> None:
        """Print each state change until the update finishes or needs attention."""
        label = ""
        while True:
            operation = self.bench.migrations.get(operation_id)
            if operation.state.label != label:
                label = operation.state.label
                self.report(label)
            if operation.is_resolved or operation.state.is_failure:
                break
            time.sleep(POLL_INTERVAL_SECONDS)
        if operation.state != "completed":
            raise BenchError(f"Update {operation_id} ended as '{label}'. Open the Admin to review it.")
