from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
import typing
from pathlib import Path

from pilot.core.server.daemon.restart import RestartWatch
from pilot.core.server.daemon.web import (
    AdminApp,
    Traffic,
    WebServer,
    keep_socket_across_exec,
    pop_inherited_fds,
)

if typing.TYPE_CHECKING:
    from pilot.core.server.daemon.monitor import MonitorLease
    from pilot.internal.tasks.worker import TaskWorker

logger = logging.getLogger("pilot.daemon")

HANDLED_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)


class PilotDaemon:
    """One bench's Pilot process: it serves the bench's Admin on its loopback port, runs the bench's
    task worker, and on a Linux host runs the host's monitor while it holds the monitor lock.

    SIGHUP drains and re-execs in place; SIGTERM and SIGINT drain and exit. A signal during start-up
    is acted on once start-up is complete, and one during the exec is kept pending for the new image."""

    restart_after_requests = 5000
    restart_idle_seconds = 600.0
    drain_seconds = 30
    join_seconds = 5.0
    worker_check_seconds = 15.0
    # Threads of the Admin, which bound its sync views and event stream steps running at once.
    admin_threads = 4

    def __init__(self, bench_root: Path) -> None:
        self.bench_root = bench_root
        self.traffic = Traffic()
        self.draining = threading.Event()
        self.restarting = threading.Event()
        # A second exit signal: the work still on the Admin's threads is not waited for.
        self.stopping_now = threading.Event()
        self.monitor_stop = threading.Event()
        self.monitor: MonitorLease | None = None
        self.worker: TaskWorker | None = None
        self.web: WebServer | None = None
        self.is_started = False
        self.startup_signals: list[int] = []

    def run(self) -> None:
        """Serve until a signal, then re-exec or exit."""
        self.handle_signals()
        self.web = self.get_web_server()
        self.start_work()
        self.finish_startup()

        RestartWatch(
            self.traffic,
            self.draining,
            lambda: self.has_active_task,
            self.restart_after_requests,
            self.restart_idle_seconds,
        ).start()
        if not self.draining.is_set():
            self.web.serve(self.on_signal)
        self.finish()

    def handle_signals(self) -> None:
        """Install the handlers, then unblock the signals a previous image blocked for its exec. This
        runs before any thread starts: threads, and the tasks they spawn, inherit the signal mask."""
        for signal_number in HANDLED_SIGNALS:
            signal.signal(signal_number, self.on_signal)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, HANDLED_SIGNALS)

    def on_signal(self, signal_number: int, frame: typing.Any = None) -> None:
        """Drain, or during start-up only record the signal: a drain while the worker starts would run
        through the registry lock that start holds."""
        if self.is_started:
            self.drain(signal_number)
        else:
            self.startup_signals.append(signal_number)

    def finish_startup(self) -> None:
        """Act on the signals recorded during start-up: an exit signal wins over SIGHUP."""
        self.is_started = True
        exit_signals = [number for number in self.startup_signals if number != signal.SIGHUP]
        if exit_signals:
            for signal_number in exit_signals:
                self.drain(signal_number)
        elif self.startup_signals:
            self.drain(signal.SIGHUP)

    def get_web_server(self) -> WebServer:
        """The Admin's web server on its port. Without the socket the process exits, so its process
        manager sees the failure; an Admin that fails to load still listens and answers 503."""
        fds = pop_inherited_fds(os.environ)
        port = self.get_admin_port(has_inherited_socket=bool(fds))
        admin = AdminApp(self.bench_root, self.admin_threads, self.traffic)
        try:
            return WebServer(admin, port, self.drain_seconds, fds)
        except OSError as error:
            raise SystemExit(
                f"The Admin of {self.bench_root} cannot listen on port {port or 'unknown'}: {error}"
            ) from error

    def get_admin_port(self, has_inherited_socket: bool) -> int | None:
        """The Admin's port from bench.toml. When it cannot be read the inherited socket serves, with
        None as the port; without one the process exits, as the port is unknown."""
        from pilot.config import BenchConfig

        try:
            return BenchConfig.read(self.bench_root, validate=False).admin.internal_port
        except Exception as error:
            if not has_inherited_socket:
                raise SystemExit(f"The Admin of {self.bench_root} has no port: {error}") from error
            logger.exception(
                "bench.toml of %s cannot be read: serving on the inherited socket", self.bench_root
            )
            return None

    def start_work(self) -> None:
        """Start the task worker, the Pilot token renewal, and the monitor lease on a Linux host."""
        from pilot.core.bench.pilot_tokens import PilotTokenRenewal
        from pilot.core.server.daemon.monitor import MonitorLease
        from pilot.internal.tasks.worker import task_workers
        from pilot.managers.platform import HostPlatform

        self.worker = task_workers.start(self.bench_root)
        threading.Thread(target=self.keep_workers_alive, name="worker-watch", daemon=True).start()
        PilotTokenRenewal(self.bench_root).start(self.draining)
        if HostPlatform().is_linux:
            self.monitor = MonitorLease(self.monitor_stop)
            self.monitor.start()

    def keep_workers_alive(self) -> None:
        """Start the worker again when its thread ended. It ends at once when another process holds the
        bench's worker lock, and nothing else would start it when that process leaves."""
        from pilot.internal.tasks.worker import task_workers

        while not self.draining.wait(self.worker_check_seconds):
            self.worker = task_workers.start(self.bench_root)

    @property
    def has_active_task(self) -> bool:
        """Whether the bench has a task queued or running. An unreadable state counts as active."""
        from pilot.managers.task import TaskActivityReader

        try:
            return TaskActivityReader(self.bench_root).read().active
        except Exception:
            return True

    @property
    def has_live_worker(self) -> bool:
        """Whether the task worker thread still runs, which after a drain means it waits for a task."""
        return self.worker is not None and self.worker.is_alive()

    def drain(self, signal_number: int, frame: typing.Any = None) -> None:
        """Start the drain. An exit signal beats a pending SIGHUP, and a second exit signal stops at once.

        A SIGHUP while a task runs is ignored: tasks are children of this process, and an exec would
        orphan them."""
        assert self.web is not None, "drain() runs only while serving"
        is_restart = signal_number == signal.SIGHUP
        if self.draining.is_set():
            if not is_restart:
                if not self.restarting.is_set():
                    self.stopping_now.set()
                self.web.stop(force=self.stopping_now.is_set())
                self.restarting.clear()
                self.web.close_socket()
            return
        if is_restart:
            if self.has_active_task:
                logger.info("SIGHUP ignored: a task is running")
                return
            if self.draining.is_set():
                # An exit signal arrived while this one read the task state, and it wins.
                return
            self.restarting.set()
        else:
            self.web.close_socket()
        self.draining.set()
        logger.info("%s: drain after %d requests", signal.Signals(signal_number).name, self.traffic.requests)
        self.stop_work()
        self.web.stop()

    def stop_work(self) -> None:
        """End the Admin's event streams, and stop the task worker and the monitor."""
        from admin.backend.draining import start_draining
        from pilot.internal.tasks.worker import task_workers

        start_draining()
        task_workers.request_drain()
        self.monitor_stop.set()

    def finish(self) -> None:
        """After the web server returned: re-exec when asked and no task runs, else exit.

        A request still on its thread finishes first, and the worker and monitor get a moment to stop,
        unless a second exit signal came, before or during that wait. On an exit the process manager's
        stop timeout bounds the wait; nothing bounds a restart in place, so that one waits the drain
        time again."""
        assert self.web is not None, "finish() runs only after serving"
        self.stop_work()
        self.web.finish_requests(self.drain_seconds if self.restarting.is_set() else None, self.stopping_now)
        if not self.stopping_now.is_set():
            self.join_work()

        if self.restarting.is_set() and not self.has_live_worker:
            self.reexec()
        else:
            self.exit_now()

    def join_work(self) -> None:
        """Wait for the monitor and the task worker, for at most the join time in all."""
        deadline = time.monotonic() + self.join_seconds
        if self.monitor is not None:
            self.monitor.join(self.join_seconds)
        if self.worker is not None:
            self.worker.join(max(0.0, deadline - time.monotonic()))

    def reexec(self) -> None:
        """Replace this process with a fresh one: same PID, same listening socket. The handled signals
        stay blocked and pending across the exec, until the new image has its handlers."""
        assert self.web is not None, "reexec() runs only after serving"
        signal.pthread_sigmask(signal.SIG_BLOCK, HANDLED_SIGNALS)
        if not self.restarting.is_set():
            # An exit signal came just before the block, and it closed the socket.
            self.exit_now()
        logger.info("re-exec")
        keep_socket_across_exec(self.web.socket, os.environ)
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, sys.orig_argv)

    def exit_now(self) -> None:
        """Exit without waiting for the task worker, which waits for its running task.

        A running task outlives this process, and the next process's worker reconciles it. A restart
        that a task held up exits 1, so a supervisor that restarts only on failure starts the next one."""
        if self.has_live_worker:
            logger.warning("a task is still running: the next process's worker takes it over")
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(1 if self.restarting.is_set() else 0)
