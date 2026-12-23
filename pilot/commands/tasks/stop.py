from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from pilot.commands import Command


@dataclass(kw_only=True)
class StopTaskWorkerCommand(Command):
    name: ClassVar[str] = "stop"
    help: ClassVar[str] = "Drain the Admin task worker and leave queued tasks waiting."
    group: ClassVar[str] = "tasks"
    runs_during_online_update: ClassVar[bool] = True

    def run(self) -> None:
        """Ask the task worker to stop."""
        from pilot.managers.task import TaskWorkerControl

        TaskWorkerControl(self.bench.path).request_stop()
        self.report("Task worker will stop after its current task.")
