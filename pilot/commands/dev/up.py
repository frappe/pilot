from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, ClassVar

from pilot.commands import Arg, BenchMode, Command


@dataclass(kw_only=True)
class DevUpCommand(Command):
    name: ClassVar[str] = "up"
    help: ClassVar[str] = "Start the app's bench in the background and return once the site answers."
    group: ClassVar[str] = "dev"
    bench_mode: ClassVar[BenchMode] = BenchMode.NONE

    timeout: Annotated[int, Arg(help="Seconds to wait for the site.")] = 120
    watch: Annotated[bool, Arg(help="Also rebuild Desk bundles on change. Uses about 2.8 GB.")] = False

    def run(self) -> None:
        """Start the workspace bench in the background."""
        from pilot.core.workspace import Workspace

        workspace = Workspace.current()
        workspace.background.start(self.timeout, self.report, watch=self.watch)
        self.report(f"Ready: {workspace.site_url}. Stop it with: pilot dev down")
