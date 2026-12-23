from __future__ import annotations

import logging
import threading
from pathlib import Path

logger = logging.getLogger("pilot.daemon")


class RecoveryWatch:
    """Looks for an online update that a crash or a reboot cut short, and has the task worker recover it."""

    check_seconds = 30.0

    def __init__(self, bench_root: Path, draining: threading.Event) -> None:
        self.bench_root = bench_root
        self.draining = draining
        self.thread = threading.Thread(target=self.watch, name="recovery-watch", daemon=True)

    def start(self) -> None:
        """Start the watch thread."""
        self.thread.start()

    def watch(self) -> None:
        """Check until the process drains. A failed check is logged and tried again."""
        from pilot.core.bench.online_update_recovery import AutomaticRecovery

        while not self.draining.wait(self.check_seconds):
            try:
                if task_id := AutomaticRecovery(self.bench_root).run():
                    logger.warning("an online update was interrupted: queued its recovery as %s", task_id)
            except Exception:
                logger.exception("cannot recover the interrupted online update")
