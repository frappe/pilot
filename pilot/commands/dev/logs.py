from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, ClassVar

from pilot.commands import Arg, BenchMode, Command


@dataclass(kw_only=True)
class DevLogsCommand(Command):
    name: ClassVar[str] = "logs"
    help: ClassVar[str] = "Print the end of the log of the last 'pilot dev start'."
    group: ClassVar[str] = "dev"
    bench_mode: ClassVar[BenchMode] = BenchMode.NONE

    lines: Annotated[int, Arg(help="How many lines to print.", short="n")] = 100
    grep: Annotated[str, Arg(help="Print only lines matching this regular expression.")] = ""

    def run(self) -> None:
        """Print the end of the background log."""
        from pilot.core.workspace import Workspace

        for line in Workspace.current().background.get_log_lines(self.lines, self.grep):
            self.report(line)
