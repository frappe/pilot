from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from pilot.commands import BenchMode, Command


@dataclass(kw_only=True)
class UpgradeCommand(Command):
    name: ClassVar[str] = "upgrade"
    group: ClassVar[str] = "admin"
    help: ClassVar[str] = "Update Pilot to the latest version and restart every bench's admin service."
    bench_mode: ClassVar[BenchMode] = BenchMode.NONE

    def run(self) -> None:
        """Upgrade Pilot and restart every bench's Admin."""
        from pilot.updater import perform_upgrade, restart_admins_with_new_code

        perform_upgrade(on_progress=self.report)
        restart_admins_with_new_code()
