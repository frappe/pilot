from __future__ import annotations

import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import ClassVar

from pilot.commands import BenchMode, Command
from pilot.exceptions import BenchError


@dataclass(kw_only=True)
class DevExecCommand(Command):
    name: ClassVar[str] = "exec"
    help: ClassVar[str] = (
        "Run a program here with the bench's Python and environment. Example: pilot dev exec -- python script.py"
    )
    group: ClassVar[str] = "dev"
    bench_mode: ClassVar[BenchMode] = BenchMode.NONE

    args: tuple[str, ...] = ()

    def run(self) -> None:
        """Run the program and exit with its code."""
        from pilot.core.workspace import Workspace

        argv = list(self.args[1:] if self.args[:1] == ("--",) else self.args)
        if not argv:
            raise BenchError("Nothing to run. Example: pilot dev exec -- python script.py")
        environment = Workspace.current().environment
        # Popen looks the program up on this process's PATH, not on the PATH in env.
        program = shutil.which(argv[0], path=environment["PATH"])
        if program is None:
            raise BenchError(f"Command not found: {argv[0]}")
        sys.exit(subprocess.run([program, *argv[1:]], env=environment).returncode)
