from __future__ import annotations

import logging
import os
import signal
import threading
from collections.abc import Callable

from pilot.core.server.daemon.web import Traffic

logger = logging.getLogger("pilot.daemon")


class RestartWatch:
    """Send SIGHUP to this process when it reached its request limit, or went idle after work, while no
    request is in flight, no work runs on an Admin thread, and no task runs. A process that served nothing
    never restarts."""

    check_seconds = 15.0

    def __init__(
        self,
        traffic: Traffic,
        draining: threading.Event,
        has_active_task: Callable[[], bool],
        restart_after_requests: int,
        restart_idle_seconds: float,
    ) -> None:
        self.traffic = traffic
        self.draining = draining
        self.has_active_task = has_active_task
        self.restart_after_requests = restart_after_requests
        self.restart_idle_seconds = restart_idle_seconds
        self.thread = threading.Thread(target=self.watch, name="restart-watch", daemon=True)

    def start(self) -> None:
        """Start the watch thread."""
        self.thread.start()

    @property
    def is_limit_reached(self) -> bool:
        """Whether the process served its request limit."""
        return self.traffic.requests >= self.restart_after_requests

    @property
    def is_idle(self) -> bool:
        """Whether the process served a request and none since the idle time."""
        return self.traffic.requests > 0 and self.traffic.idle_seconds >= self.restart_idle_seconds

    @property
    def is_restart_due(self) -> bool:
        """Whether a restart can release memory now without cutting any work short."""
        if self.traffic.is_busy or not (self.is_limit_reached or self.is_idle):
            return False
        return not self.has_active_task()

    def watch(self) -> None:
        """Check until the process drains. A SIGHUP the process ignores is sent again on a later check."""
        while not self.draining.wait(self.check_seconds):
            if self.is_restart_due:
                logger.info(
                    "restart after %d requests, idle %.0fs", self.traffic.requests, self.traffic.idle_seconds
                )
                os.kill(os.getpid(), signal.SIGHUP)
