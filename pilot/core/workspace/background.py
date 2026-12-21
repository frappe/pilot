from __future__ import annotations

import re
import subprocess
import sys
import time
import urllib.request
from collections import deque
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.exceptions import BenchError
from pilot.internal.host_resources import LocalPort

if TYPE_CHECKING:
    from collections.abc import Callable

    from pilot.core.workspace import Workspace
    from pilot.managers.processes.local import ProcessManager

ANSI_COLOR = re.compile(r"\x1b\[[0-9;]*m")


class BackgroundRunner:
    """Runs the bench detached from the terminal."""

    stop_timeout_seconds = 30
    failure_log_lines = 30

    def __init__(self, workspace: "Workspace") -> None:
        self.workspace = workspace
        self.bench = workspace.bench

    @cached_property
    def process_manager(self) -> "ProcessManager":
        """The manager of the development processes."""
        from pilot.managers.processes.local import ProcessManager

        return ProcessManager(self.bench)

    @property
    def log_file(self) -> Path:
        """The output of the last background start."""
        return self.bench.logs_path / "dev.log"

    @property
    def is_healthy(self) -> bool:
        """Whether the site answers a ping and realtime accepts connections."""
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.bench.config.http_port}/api/method/ping",
            headers={"Host": self.workspace.site.config.name},
        )
        try:
            with urllib.request.urlopen(request, timeout=2):
                return LocalPort(self.bench.realtime_port).is_listening
        except OSError:
            return False

    def start(self, timeout: int, on_progress: "Callable[[str], None]", watch: bool = True) -> None:
        """Start the bench and return once it is healthy. A start that fails or takes too long is stopped."""
        if self.process_manager.is_running():
            on_progress(
                f"Bench '{self.bench.config.name}' is already running. Waiting for {self.workspace.site_url}"
            )
            self.wait_until_healthy(None, timeout)
            return
        self.workspace.ensure_ready()
        on_progress(f"Starting {self.workspace.site_url} (log: {self.log_file})")
        process = self.spawn(watch)
        try:
            self.wait_until_healthy(process, timeout)
        except BaseException:
            process.terminate()
            process.wait(timeout=self.stop_timeout_seconds)
            raise

    def spawn(self, watch: bool) -> subprocess.Popen:
        """Run the foreground start in its own session, so it outlives this command."""
        from pilot.core.server import Server

        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        with self.log_file.open("wb") as log:
            return subprocess.Popen(
                [
                    sys.executable,
                    str(Server().root / "bin" / "pilot"),
                    "dev",
                    "start",
                    "--foreground",
                    "--watch" if watch else "--no-watch",
                ],
                cwd=self.workspace.root,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

    def wait_until_healthy(self, process: subprocess.Popen | None, timeout: int) -> None:
        """Wait for the site; raise with the end of the log when it does not come up."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process and process.poll() is not None:
                raise BenchError(f"The bench stopped while starting.\n{self.failure_log}")
            # Before the runner writes its pid file, a ping could reach a leftover process.
            if self.process_manager.is_running() and self.is_healthy:
                return
            time.sleep(0.5)
        raise BenchError(
            f"{self.workspace.site_url} did not answer within {timeout} seconds.\n{self.failure_log}"
        )

    @property
    def failure_log(self) -> str:
        """The end of the log, for an error message."""
        return "\n".join([*self.get_log_lines(self.failure_log_lines), f"Full log: {self.log_file}"])

    def stop(self) -> bool:
        """Stop the bench and wait until it is gone. False when it was not running."""
        manager = self.process_manager
        pid = manager.running_pid
        if pid is not None:
            manager.stop()
            deadline = time.monotonic() + self.stop_timeout_seconds
            while manager.is_process_alive(pid):
                if time.monotonic() > deadline:
                    raise BenchError(
                        f"Process {pid} did not stop within {self.stop_timeout_seconds} seconds."
                    )
                time.sleep(0.2)
        return manager.stop_orphans() or pid is not None

    def get_log_lines(self, count: int, pattern: str = "") -> list[str]:
        """The last lines of the log without colors, only those matching the regular expression when given."""
        if not self.log_file.exists():
            return []
        try:
            matcher = re.compile(pattern)
        except re.error as error:
            raise BenchError(f"Invalid pattern '{pattern}': {error}") from error
        with self.log_file.open(errors="replace") as log:
            lines = (ANSI_COLOR.sub("", line).rstrip() for line in log)
            return list(deque((line for line in lines if matcher.search(line)), maxlen=count))
