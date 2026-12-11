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

    The lock file stays open while the monitor runs, so the kernel releases the lock only when the process
    exits or execs, or when the monitor fails to start. Another daemon, or this one after a failed start, tries
    again every `retry_seconds` and takes over then."""

    retry_seconds = 30.0

    def __init__(self, stop: threading.Event) -> None:
        self.stop = stop
        self.handle: IO | None = None
        self.monitor_threads: list[threading.Thread] = []
        # Set by the lease thread, so a failed start ends its threads without stopping the daemon.
        self.monitor_threads_stop = threading.Event()
        self.thread = threading.Thread(target=self.hold, name="monitor-lease", daemon=True)

    def start(self) -> None:
        """Start the lease thread."""
        self.thread.start()

    @property
    def is_held(self) -> bool:
        """Whether this process holds the monitor lock."""
        return self.handle is not None

    def hold(self) -> None:
        """Try the lock until this process holds it and the monitor starts, then run the monitor until `stop`."""
        while not self.stop.is_set():
            self.try_acquire()
            if self.is_held:
                self.run_monitor()
            self.stop.wait(self.retry_seconds)

    def run_monitor(self) -> None:
        """Run the monitor threads until `stop` is set. Release the lock when they fail to start."""
        self.monitor_threads_stop = threading.Event()
        try:
            self.monitor_threads = start_monitor_threads(self.monitor_threads_stop)
        except Exception:
            logger.exception("cannot start the monitor")
            self.monitor_threads_stop.set()
            self.release()
            return
        self.stop.wait()
        self.monitor_threads_stop.set()

    def release(self) -> None:
        """Release the monitor lock."""
        if self.handle is not None:
            self.handle.close()
            self.handle = None

    def try_acquire(self) -> None:
        """Take the monitor lock if it is free, without waiting. A lock that fails for another reason is logged."""
        path = monitor_lock_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = PrivateFile(path).open("a")
        except OSError:
            logger.exception("cannot open the monitor lock %s", path)
            return
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
        except OSError:
            handle.close()
            logger.exception("cannot take the monitor lock %s", path)
        else:
            self.handle = handle

    def join(self, timeout: float) -> None:
        """Wait for the lease thread and the monitor threads, for at most `timeout` seconds in all."""
        deadline = time.monotonic() + timeout
        self.thread.join(timeout)
        for thread in self.monitor_threads:
            thread.join(max(0.0, deadline - time.monotonic()))
