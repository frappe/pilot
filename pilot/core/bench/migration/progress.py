from __future__ import annotations

from typing import TYPE_CHECKING, Literal, TypedDict

from pilot.exceptions import TaskNotFoundError
from pilot.managers.task import TaskReader

if TYPE_CHECKING:
    from pilot.core.bench.migration.operation import MigrationOperation

StepStatus = Literal["pending", "running", "done", "failed"]


class MigrationStep(TypedDict):
    key: str
    label: str
    status: StepStatus


class MigrationTaskProgress(TypedDict):
    status: str
    exit_code: int | None
    steps: list[MigrationStep]
    activity: str | None
    percent: int | None
    error: str | None


_FORWARD_STATES = {"preparing", "backing_up", "updating", "migrating", "retrying"}

# A person reads these when the migration left no diagnosis, such as after a restore.
_ENDED_MESSAGES = {
    "stopped": "The update was stopped before it changed the site.",
    "reverted": "The update did not finish. The site was restored to its earlier state.",
}


class MigrationProgress:
    """A migration seen as one task: its forward steps, the running chain task's
    latest line, and the failure message, for a client that tracks the root task."""

    def __init__(self, operation: "MigrationOperation") -> None:
        self.operation = operation

    def as_task_data(self) -> MigrationTaskProgress:
        """The task fields a client reads to show the whole migration."""
        status, exit_code = self.status
        is_running = status == "running"
        activity, percent = self.get_running_activity() if is_running else (None, None)
        return {
            "status": status,
            "exit_code": exit_code,
            "steps": self.steps,
            "activity": activity,
            "percent": percent,
            "error": None if is_running or status == "success" else self.error,
        }

    @property
    def status(self) -> tuple[str, int | None]:
        """Success once completed. Failed once it leaves the forward phases: a failure,
        a restore that runs after one, or any other end."""
        state = self.operation.state
        if state == "completed":
            return "success", 0
        if state.name not in _FORWARD_STATES:
            return "failed", 1
        return "running", None

    @property
    def steps(self) -> list[MigrationStep]:
        """Each forward phase this migration runs, as done, running, failed or pending."""
        phases = self.phases
        if self.operation.state == "completed":
            return [{"key": key, "label": label, "status": "done"} for key, label in phases]

        keys = [key for key, _ in phases]
        current = self.current_phase
        position = keys.index(current) if current in keys else 0
        current_status: StepStatus = "running" if self.operation.state.name in _FORWARD_STATES else "failed"
        return [
            {
                "key": key,
                "label": label,
                "status": "done" if index < position else current_status if index == position else "pending",
            }
            for index, (key, label) in enumerate(phases)
        ]

    @property
    def phases(self) -> list[tuple[str, str]]:
        """The forward phases, without backups when safeguards are off and without the app
        update for a plain site migrate."""
        operation = self.operation
        phases = []
        if not operation.safeguards_disabled and operation.sites:
            phases.append(("backing_up", "Back up site"))
        if operation.apps:
            phases.append(("updating", "Update apps"))
        if operation.sites:
            phases.append(("migrating", "Migrate sites" if len(operation.sites) > 1 else "Migrate site"))
        phases.append(("restarting_services", "Restart services"))
        return phases

    @property
    def current_phase(self) -> str:
        """The phase that runs now, or the one that failed. The restart runs inside the
        migrating state once every site has migrated."""
        operation = self.operation
        state = operation.state.name
        phase = state if state in {"backing_up", "updating", "migrating"} else operation.return_state or ""
        if phase == "migrating" and all(site.migration_status == "success" for site in operation.sites):
            return "restarting_services"
        return phase

    @property
    def error(self) -> str:
        """The failure message a person reads."""
        diagnosis = self.operation.diagnosis or {}
        state = self.operation.state.name
        return diagnosis.get("message") or _ENDED_MESSAGES.get(state) or "The update did not finish."

    def get_running_activity(self) -> tuple[str | None, int | None]:
        """The latest output line and percentage of the chain task that runs now."""
        chain = self.operation.chain
        task_id = chain[-1].get("task_id") if chain else None
        if not isinstance(task_id, str):
            return None, None

        reader = TaskReader(self.operation.bench.path)
        try:
            progress = reader.get_progress(reader.read_task(task_id))
        except (TaskNotFoundError, OSError):
            return None, None
        return progress["activity"], progress["percent"]
