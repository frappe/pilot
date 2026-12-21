from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, ClassVar

from pilot.commands import Arg, BenchMode, Command


@dataclass(kw_only=True)
class DevStartCommand(Command):
    name: ClassVar[str] = "start"
    help: ClassVar[str] = "Run the app's bench in the foreground until Ctrl-C."
    group: ClassVar[str] = "dev"
    bench_mode: ClassVar[BenchMode] = BenchMode.NONE

    watch: Annotated[bool, Arg(help="Rebuild Desk bundles on change, when bench.toml turns that on.")] = True

    def run(self) -> None:
        """Start the workspace bench."""
        from pilot.core.workspace import Workspace

        Workspace.current().start(on_progress=self.report, watch=self.watch)
