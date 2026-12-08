from __future__ import annotations

import fcntl
import logging
import threading
import time
from typing import IO

from pilot.config.monitor import monitor_lock_path
from pilot.core.server.monitoring import start_monitor_threads
from pilot.internal.private_files import PrivateFile

logger = logging.getLogger("pilot.daemon")


class MonitorLease:
    """The host's monitor, run by the one Pilot daemon that holds the host's monitor lock.

    The lock file stays open for the life of the process, so the kernel releases the lock only when
    the process exits or execs. Another daemon tries again every `retry_seconds` and takes over then."""

    retry_seconds = 30.0

    def __init__(self, stop: threading.Event) -> None:
        self.stop = stop
        self.handle: IO | None = None
        self.monitor_threads: list[threading.Thread] = []
        self.thread = threading.Thread(target=self.hold, name="monitor-lease", daemon=True)

    def start(self) -> None:
        """Start the lease thread."""
        self.thread.start()

    @property
    def is_held(self) -> bool:
        """Whether this process holds the monitor lock."""
        return self.handle is not None

    def hold(self) -> None:
        """Try the lock until this process holds it, then start the monitor once."""
        while not self.stop.is_set():
            if self.try_acquire():
                self.monitor_threads = start_monitor_threads(self.stop)
                return
            self.stop.wait(self.retry_seconds)

    def try_acquire(self) -> bool:
        """Take the monitor lock without waiting. A lock that fails for another reason is logged."""
        path = monitor_lock_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = PrivateFile(path).open("a")
        except OSError:
            logger.exception("cannot open the monitor lock %s", path)
            return False
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            return False
        except OSError:
            handle.close()
            logger.exception("cannot take the monitor lock %s", path)
            return False
        self.handle = handle
        return True

    def join(self, timeout: float) -> None:
        """Wait for the lease thread and the monitor threads, for at most `timeout` seconds in all."""
        deadline = time.monotonic() + timeout
        self.thread.join(timeout)
        for thread in self.monitor_threads:
            thread.join(max(0.0, deadline - time.monotonic()))
