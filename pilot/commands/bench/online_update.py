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
        bool, Arg(help="Undo an interrupted online update, or go on with it when it had begun to switch.")
    ] = False
    watch: Annotated[
        int, Arg(help="Seconds to watch the new release for failing requests before the old one goes.")
    ] = 60
    force: Annotated[bool, Arg(help="Start even when memory is short or the server is busy.")] = False

    def run(self) -> None:
        """Update the bench, or recover an interrupted update."""
        from pilot.core.bench.online_update import OnlineUpdate

        update = OnlineUpdate(self.bench, on_progress=self.report)
        update.watch_seconds = self.watch
        update.is_forced = self.force
        if self.recover:
            update.recover()
        else:
            update.run()
