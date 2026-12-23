from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from pilot.tasks import Task


@dataclass(kw_only=True)
class OnlineUpdateTask(Task):
    """Update every app while the sites keep serving, or recover an update that was cut short."""

    command: ClassVar[str] = "online-update"
    # A killed update leaves the standby serving until a recovery, so nobody may stop it halfway.
    is_cancellable_while_running: ClassVar[bool] = False
    timeout_seconds: ClassVar[int] = 86400
    static_resource_keys: ClassVar[tuple[str, ...]] = ("bench:update",)

    recover: bool = False
    watch: int = 60
    force: bool = False

    def ensure_can_queue(self) -> None:
        """Let a recovery in, as it is what frees the bench. The update's lock keeps it out while one runs."""
        if not self.recover:
            super().ensure_can_queue()

    def run(self) -> None:
        """Update the bench, or recover an interrupted update."""
        from pilot.core.bench.online_update import OnlineUpdate

        update = OnlineUpdate(self.bench, on_progress=self.report, on_step=self.step)
        update.watch_seconds = self.watch
        update.is_forced = self.force
        if self.recover:
            update.recover()
        else:
            update.run()


if __name__ == "__main__":
    OnlineUpdateTask.main()
