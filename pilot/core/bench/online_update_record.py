from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.exceptions import BenchError, OnlineUpdateActiveError
from pilot.internal.atomic_file import atomic_write_private_text, exclusive_file_lock

if TYPE_CHECKING:
    from pilot.core.bench import Bench

FILE_NAME = "online-update.json"


class UpdatePhase(StrEnum):
    COPYING = "copying"  # the bench is unchanged
    UPDATING = "updating"  # the bench changes while the standby serves
    SWITCHING = "switching"  # the new release starts to serve, and the standby can still take over again
    FINISHING = "finishing"  # the standby goes, so the only way is forward
    UNFINISHED = "unfinished"  # the bench is whole again, but the last steps failed


@dataclass
class OnlineUpdateRecord:
    """What an online update has to know to go on after a crash or a reboot."""

    path: Path
    release: str
    revisions: dict[str, tuple[str, str]] = field(default_factory=dict)
    phase: UpdatePhase = UpdatePhase.COPYING
    has_built: bool = False
    # Where nginx's access log ended when the new release began to serve.
    switched_at: int | None = None
    # An earlier update still has steps to finish, also when this one is undone.
    is_earlier_unfinished: bool = False
    # What AutomaticRecovery tried, and the time (epoch) of its next attempt.
    recovery_attempts: int = 0
    next_recovery_at: float = 0

    @classmethod
    def load(cls, bench_path: Path) -> OnlineUpdateRecord | None:
        """The bench's saved record, if any."""
        path = bench_path / FILE_NAME
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            return None
        except ValueError as error:
            raise BenchError(f"Could not read {path}: {error}") from error
        revisions = {app: (branch, sha) for app, (branch, sha) in data.pop("revisions").items()}
        return cls(path=path, revisions=revisions, phase=UpdatePhase(data.pop("phase")), **data)

    @property
    def is_blocking(self) -> bool:
        """Whether nothing else may change the bench."""
        return self.phase is not UpdatePhase.UNFINISHED

    def save(self) -> None:
        """Write the record so that it survives a power cut."""
        data = asdict(self)
        del data["path"]
        atomic_write_private_text(self.path, json.dumps(data, indent=2))

    def move_to(self, phase: UpdatePhase) -> None:
        """Save the phase the update enters."""
        self.phase = phase
        self.save()

    def close(self) -> None:
        """Forget an update that ended, unless an earlier one still has steps to finish."""
        if self.is_earlier_unfinished:
            self.move_to(UpdatePhase.UNFINISHED)
        else:
            self.path.unlink(missing_ok=True)


@contextmanager
def online_update_lock(bench_path: Path) -> Iterator[None]:
    """Hold the bench for one online update; raise when another one runs."""
    try:
        with exclusive_file_lock(bench_path / "online-update", blocking=False):
            yield
    except BlockingIOError as error:
        raise OnlineUpdateActiveError(f"An online update of {bench_path.name} is running.") from error


def ensure_no_online_update(bench: "Bench") -> None:
    """Raise when an online update holds the bench. Its code and services are not whole until it ends."""
    record = OnlineUpdateRecord.load(bench.path)
    if record and record.is_blocking:
        name = bench.path.name
        raise OnlineUpdateActiveError(
            f"An online update of {name} is running, or was interrupted. Wait for it to end. "
            f"Pilot recovers an interrupted one by itself. To do it now, run: pilot -b {name} online-update --recover"
        )
