from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Annotated, ClassVar

from pilot.commands import Arg, BenchMode, Command


@dataclass(kw_only=True)
class DevInfoCommand(Command):
    name: ClassVar[str] = "info"
    help: ClassVar[str] = "Show the bench behind the app in the current directory."
    group: ClassVar[str] = "dev"
    bench_mode: ClassVar[BenchMode] = BenchMode.NONE

    json: Annotated[bool, Arg(help="Print paths, ports and health as JSON.")] = False

    def run(self) -> None:
        """Print the workspace bench details."""
        from pilot.core.workspace import Workspace

        workspace = Workspace.current()
        if self.json:
            self.report(json.dumps(workspace.details, indent=2))
            return
        bench = workspace.bench
        rows = {
            "App": f"{workspace.app_name} ({workspace.root})",
            "Bench": f"{bench.config.name} ({bench.path})",
            "Frappe": bench.config.framework_app.branch,
            "Database": bench.config.db_type,
            "Site": workspace.site_url,
            "Status": "running" if workspace.is_running else "stopped",
        }
        for label, value in rows.items():
            self.report(f"{label:<10}{value}")
