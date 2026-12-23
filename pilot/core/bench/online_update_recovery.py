from __future__ import annotations

import time
from pathlib import Path

from pilot.core.bench import Bench
from pilot.core.bench.online_update_record import OnlineUpdateRecord, online_update_lock
from pilot.exceptions import OnlineUpdateActiveError


class AutomaticRecovery:
    """Queues the recovery of an online update that ended without letting go of its bench.

    The update holds a file lock that the kernel frees when its process dies, so a blocking record without
    a held lock means that nothing works on it anymore."""

    # A cause such as a network outage can pass, so each attempt waits longer. Then an operator has to look.
    waits_after_attempt = (600, 1800, 1800)

    def __init__(self, bench_root: Path) -> None:
        self.bench_root = bench_root

    def run(self) -> str | None:
        """Queue a recovery when one is due, and return its task id."""
        if not self.is_blocked or self.has_task:
            return None
        try:
            with online_update_lock(self.bench_root):
                is_due = self.claim_attempt()
        except OnlineUpdateActiveError:
            return None
        return self.queue() if is_due else None

    @property
    def is_blocked(self) -> bool:
        """Whether an online update holds the bench, whether it still runs or not."""
        record = OnlineUpdateRecord.load(self.bench_root)
        return record is not None and record.is_blocking

    @property
    def has_task(self) -> bool:
        """Whether a task runs or waits, such as a recovery that someone queued."""
        from pilot.managers.task import TaskActivityReader

        activity = TaskActivityReader(self.bench_root).read()
        return activity.active or activity.queued_tasks > 0

    def claim_attempt(self) -> bool:
        """Count an attempt when one is due. Saved before the task is queued, so a crash cannot add attempts."""
        record = OnlineUpdateRecord.load(self.bench_root)
        if (
            record is None
            or not record.is_blocking
            or record.recovery_attempts > len(self.waits_after_attempt)
        ):
            return False
        if time.time() < record.next_recovery_at:
            return False
        is_out_of_attempts = record.recovery_attempts == len(self.waits_after_attempt)
        if not is_out_of_attempts:
            record.next_recovery_at = time.time() + self.waits_after_attempt[record.recovery_attempts]
        record.recovery_attempts += 1
        record.save()
        if is_out_of_attempts:
            self.notify_stuck()
        return not is_out_of_attempts

    def queue(self) -> str:
        """Queue the recovery."""
        from pilot.tasks.online_update import OnlineUpdateTask

        return OnlineUpdateTask.queue(Bench(self.bench_root), recover=True)

    def notify_stuck(self) -> None:
        """Tell the operators that the bench waits for them."""
        from pilot.core.notification.events import raise_event

        bench = Bench(self.bench_root)
        raise_event(
            bench,
            event="online_update_stuck",
            title="An interrupted online update needs your help",
            category="Updates",
            severity="Error",
            message=f"The sites still work, but {len(self.waits_after_attempt)} recoveries failed. See their task "
            f"logs, then run: pilot -b {bench.config.name} online-update --recover",
        )
