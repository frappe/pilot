from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, ClassVar

from pilot.commands import Arg, BenchMode, Command


@dataclass(kw_only=True)
class DevStartCommand(Command):
    name: ClassVar[str] = "start"
    help: ClassVar[str] = "Start the app's bench in the background and return once the site answers."
    group: ClassVar[str] = "dev"
    bench_mode: ClassVar[BenchMode] = BenchMode.NONE

    foreground: Annotated[bool, Arg(help="Stay attached and print the output until Ctrl-C.")] = False
    timeout: Annotated[int, Arg(help="Seconds to wait for the site in the background.")] = 120
    watch: Annotated[bool, Arg(help="Rebuild Desk bundles on change, when bench.toml turns that on.")] = True

    def run(self) -> None:
        """Start the workspace bench."""
        from pilot.core.workspace import ADMIN_PASSWORD, Workspace

        workspace = Workspace.current()
        if self.foreground:
            workspace.start(on_progress=self.report, watch=self.watch)
            return
        workspace.background.start(self.timeout, self.report, watch=self.watch)
        self.report(f"Ready: {workspace.site_url} (Administrator / {ADMIN_PASSWORD})")
        self.report("Logs: pilot dev logs. Stop: pilot dev stop")
