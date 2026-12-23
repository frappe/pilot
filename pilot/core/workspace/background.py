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
from pilot.managers.processes.spawned import PidFile, locked_directory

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
                raise BenchError(
                    f"Bench '{self.bench.config.name}' is being deleted, or its setup is incomplete. "
                    "Run: pilot dev setup"
                ) from error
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
        try:
            self.process_manager.stop_orphans()
        except BenchError as error:
            # The caller raises why the start failed.
            print(error, file=sys.stderr)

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
        """Stop the bench and wait until it is gone. False when it was not running. Raise when a
        process is still there."""
        manager = self.process_manager
        manager.ensure_no_legacy_runner()
        runner = self.wait_for_runner()
        if runner is None:
            return any(self.bench.pids_path.glob("*.pid")) and self.clear_leftovers()
        # Not manager.stop(), which would signal a runner that started since.
        for number in (signal.SIGTERM, signal.SIGKILL):
            with suppress(ProcessLookupError):
                os.kill(runner[0], number)
            if self.wait_until_gone(runner):
                self.clear_leftovers()
                return True
        raise BenchError(f"Process {runner[0]} could not be killed.")

    def clear_leftovers(self) -> bool:
        """Stop what a runner left behind. Raise when another start took over, so that a stop never
        hides a running bench."""
        manager = self.process_manager
        with manager.claim(self.stop_timeout_seconds):
            return manager.clear_leftovers()

    def wait_for_runner(self) -> tuple[int, str] | None:
        """The pid and start of the runner. A background start has none for its first moments, so
        this waits for it. None when the bench neither runs nor starts."""
        manager = self.process_manager
        deadline = time.monotonic() + self.stop_timeout_seconds
        while True:
            # Checked first: a start could finish between the two checks.
            is_starting = self.is_starting
            runner = PidFile(manager.pid_file).record
            if manager.is_runner(runner):
                return runner
            if not is_starting:
                return None
            if time.monotonic() > deadline:
                raise BenchError(
                    f"Bench '{self.bench.config.name}' is being started or deleted. Try again later."
                )
            time.sleep(0.1)

    @property
    def is_starting(self) -> bool:
        """Whether a background start is at work, or a drop, which holds the same lock."""
        try:
            with locked_directory(self.bench.pids_path, 0):
                return False
        except TimeoutError:
            return True
        except FileNotFoundError:
            return False

    def wait_until_gone(self, runner: tuple[int, str]) -> bool:
        """Whether this runner ends within the timeout. A later one can have the same pid."""
        deadline = time.monotonic() + self.stop_timeout_seconds
        while self.process_manager.is_runner(runner):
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
