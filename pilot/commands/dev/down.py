from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from pilot.commands import BenchMode, Command


@dataclass(kw_only=True)
class DevDownCommand(Command):
    name: ClassVar[str] = "down"
    help: ClassVar[str] = (
        "Stop the app's bench, however it was started, and processes a killed run left behind."
    )
    group: ClassVar[str] = "dev"
    bench_mode: ClassVar[BenchMode] = BenchMode.NONE

    def run(self) -> None:
        """Stop the workspace bench."""
        from pilot.core.workspace import Workspace

        workspace = Workspace.current()
        name = workspace.bench.config.name
        stopped = workspace.background.stop()
        self.report(f"Stopped bench '{name}'." if stopped else f"Bench '{name}' is not running.")
