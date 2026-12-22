from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, ClassVar

from pilot.commands import Arg, Command


@dataclass(kw_only=True)
class OnlineUpdateCommand(Command):
    name: ClassVar[str] = "online-update"
    help: ClassVar[str] = "Update every app while the sites keep serving, or refuse and change nothing."

    finish: Annotated[bool, Arg(help="Only finish an online update that stopped after the switch.")] = False

    def run(self) -> None:
        """Update the bench, or finish an earlier update."""
        from pilot.core.bench.online_update import OnlineUpdate

        update = OnlineUpdate(self.bench, on_progress=self.report)
        if self.finish:
            update.finish()
        else:
            update.run()
