from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from typing import ClassVar, Literal

from pilot.exceptions import DatabaseError
from pilot.tasks import Task, step


@dataclass(kw_only=True)
class SetPerformanceSchemaTask(Task):
    command: ClassVar[str] = "set-performance-schema"
    static_resource_keys: ClassVar[tuple[str, ...]] = ("database-server",)
    timeout_seconds: ClassVar[int] = 300
    is_cancellable_while_running: ClassVar[bool] = False
    _AUDIT_ARG_KEYS: ClassVar[tuple[str, ...]] = ("state",)

    state: Literal["enabled", "disabled"]

    def run(self) -> None:
        """Turn the Performance Schema on or off."""
        if self.state not in ("enabled", "disabled"):
            raise DatabaseError("Performance Schema state must be 'enabled' or 'disabled'.")
        self.configure()

    @step(
        "configure",
        lambda self: f"{'Enabling' if self.state == 'enabled' else 'Disabling'} Performance Schema",
    )
    def configure(self) -> None:
        """Change the Performance Schema setting, with the restart in its own step."""
        with ExitStack() as restart_step:

            def show_restart(progress: str) -> None:
                if progress == "restart_started":
                    restart_step.enter_context(
                        self.step("restart", "Restarting MariaDB", "lucide-refresh-cw")
                    )
                elif progress == "restart_failed":
                    self.mark_step_failed("restart")
                else:
                    restart_step.close()

            self.bench.database_host.set_performance_schema(self.state == "enabled", on_progress=show_restart)


if __name__ == "__main__":
    SetPerformanceSchemaTask.main()
