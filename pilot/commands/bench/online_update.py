from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, ClassVar

from pilot.commands import Arg, Command


@dataclass(kw_only=True)
class OnlineUpdateCommand(Command):
    name: ClassVar[str] = "online-update"
    help: ClassVar[str] = "Update every app while the sites keep serving, or refuse and change nothing."

    runs_during_online_update: ClassVar[bool] = True

    recover: Annotated[
        bool, Arg(help="Undo an interrupted online update, or complete it when it had begun to switch.")
    ] = False

    def run(self) -> None:
        """Update the bench, or recover an interrupted update."""
        from pilot.core.bench.online_update import OnlineUpdate

        update = OnlineUpdate(self.bench, on_progress=self.report)
        if self.recover:
            update.recover()
        else:
            update.run()
