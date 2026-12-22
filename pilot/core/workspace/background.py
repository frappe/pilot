from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from collections import deque
from contextlib import ExitStack, contextmanager, suppress
from functools import cached_property
from http.client import HTTPException
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.exceptions import BenchError
from pilot.internal.host_resources import LocalPort
from pilot.managers.processes.spawned import locked_directory

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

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
        """Whether Frappe answers a ping, realtime accepts connections and the runner's own processes are up."""
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.bench.config.http_port}/api/method/ping",
            headers={"Host": self.workspace.site.config.name},
        )
        try:
            # A proxy from the environment cannot reach this host's loopback address.
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                request, timeout=2
            ) as response:
                answer = json.load(response)
        except (OSError, HTTPException, ValueError):
            return False
        return (
            answer == {"message": "pong"}
            and LocalPort(self.bench.realtime_port).is_listening
            and self.process_manager.is_launched
        )

    def start(self, timeout: int, on_progress: "Callable[[str], None]", watch: bool = True) -> None:
        """Start the bench and return once it is healthy. A start that fails or takes too long is
        stopped. A second start waits for the first one."""
        self.workspace.ensure_ready()
        began = time.monotonic()
        with self.claim_start(timeout):
            # A drop could have finished during the wait.
            self.workspace.ensure_ready()
            self.process_manager.ensure_no_legacy_runner()
            waited = time.monotonic() - began
            if self.process_manager.is_running():
                on_progress(
                    f"Bench '{self.bench.config.name}' is already running. Waiting for {self.workspace.site_url}"
                )
                self.wait_until_healthy(None, timeout, waited)
                return
            on_progress(f"Starting {self.workspace.site_url} (log: {self.log_file})")
            process = self.spawn(watch)
            try:
                self.wait_until_healthy(process, timeout, waited)
            except BaseException:
                self.abort(process)
                raise

    @contextmanager
    def claim_start(self, timeout: float) -> "Iterator[None]":
        """Be the only background start, or keep one from beginning."""
        with ExitStack() as stack:
            try:
                stack.enter_context(locked_directory(self.bench.pids_path, timeout))
            except FileNotFoundError as error:
                raise BenchError(f"Bench '{self.bench.config.name}' is being deleted.") from error
            except TimeoutError as error:
                raise BenchError(f"Another start did not finish within {timeout} seconds.") from error
            yield

    def abort(self, process: subprocess.Popen) -> None:
        """Stop a start that failed, with everything it started."""
        process.terminate()
        try:
            process.wait(timeout=self.stop_timeout_seconds)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        self.process_manager.stop_orphans()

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

    def wait_until_healthy(self, process: subprocess.Popen | None, timeout: int, waited: float = 0) -> None:
        """Wait for the site; raise with the end of the log when it does not come up.
        `waited` is the part of the timeout that is already used."""
        deadline = time.monotonic() + timeout - waited
        while True:
            if process and process.poll() is not None:
                raise BenchError(f"The bench stopped while starting.\n{self.failure_log}")
            is_running = self.process_manager.is_running()
            if is_running and self.is_healthy:
                return
            if process is None and not is_running:
                raise BenchError(f"The bench stopped while starting.\n{self.failure_log}")
            if time.monotonic() >= deadline:
                break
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
        manager.ensure_no_legacy_runner()
        pid = manager.running_pid
        if pid is not None:
            # Not manager.stop(), which would signal a runner that started since.
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
            if not self.wait_until_gone(pid):
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
                if not self.wait_until_gone(pid):
                    raise BenchError(f"Process {pid} could not be killed.")
        return manager.stop_orphans() or pid is not None

    def wait_until_gone(self, pid: int) -> bool:
        """Whether the runner with this pid ends within the timeout."""
        deadline = time.monotonic() + self.stop_timeout_seconds
        while self.process_manager.running_pid == pid:
            if time.monotonic() > deadline:
                return False
            time.sleep(0.2)
        return True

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
