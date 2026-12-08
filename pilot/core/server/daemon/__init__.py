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


class PilotDaemon:
    """One bench's Pilot process: it serves the bench's Admin on its loopback port, runs the bench's
    task worker, and on a Linux host runs the host's monitor while it holds the monitor lock.

    SIGHUP drains and re-execs in place; SIGTERM and SIGINT drain and exit."""

    restart_after_requests = 5000
    restart_idle_seconds = 600.0
    drain_seconds = 30
    join_seconds = 5.0
    worker_check_seconds = 15.0
    # Threads of the Admin, which bound its concurrent requests and open event streams.
    admin_threads = 4

    def __init__(self, bench_root: Path) -> None:
        self.bench_root = bench_root
        self.traffic = Traffic()
        self.draining = threading.Event()
        self.restarting = threading.Event()
        # A second exit signal: the requests still on their threads are not waited for.
        self.stopping_now = threading.Event()
        self.monitor_stop = threading.Event()
        self.monitor: MonitorLease | None = None
        self.worker: TaskWorker | None = None
        self.web: WebServer | None = None

    def run(self) -> None:
        """Serve until a signal, then re-exec or exit."""
        self.web = self.get_web_server()
        # The worker starts before the handlers: a signal that arrives while it starts must not drain
        # through the registry lock that start holds.
        self.start_work()
        for signal_number in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            signal.signal(signal_number, self.drain)

        RestartWatch(
            self.traffic,
            self.draining,
            lambda: self.has_active_task,
            self.restart_after_requests,
            self.restart_idle_seconds,
        ).start()
        self.web.serve(self.drain)
        self.finish()

    def get_web_server(self) -> WebServer:
        """The Admin's web server on its port. Without the socket the process exits, so its process
        manager sees the failure; an Admin that fails to load still listens and answers 503."""
        from pilot.config import BenchConfig

        port = BenchConfig.read(self.bench_root, validate=False).admin.internal_port
        admin = AdminApp(self.bench_root, self.admin_threads, self.traffic)
        try:
            return WebServer(admin, port, self.drain_seconds, pop_inherited_fds(os.environ))
        except OSError as error:
            raise SystemExit(
                f"The Admin of {self.bench_root} cannot listen on port {port}: {error}"
            ) from error

    def start_work(self) -> None:
        """Start the task worker, and the monitor lease on a Linux host."""
        from pilot.core.server.daemon.monitor import MonitorLease
        from pilot.internal.tasks.worker import task_workers
        from pilot.managers.platform import HostPlatform

        self.worker = task_workers.start(self.bench_root)
        threading.Thread(target=self.keep_workers_alive, name="worker-watch", daemon=True).start()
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

        A request still on its thread finishes first, unless a second exit signal came. On an exit the
        process manager's stop timeout bounds the wait; nothing bounds a restart in place, so that one
        waits the drain time again."""
        assert self.web is not None, "finish() runs only after serving"
        self.stop_work()
        if not self.stopping_now.is_set():
            self.web.finish_requests(self.drain_seconds if self.restarting.is_set() else None)
        deadline = time.monotonic() + self.join_seconds
        if self.monitor is not None:
            self.monitor.join(self.join_seconds)
        if self.worker is not None:
            self.worker.join(max(0.0, deadline - time.monotonic()))

        if self.restarting.is_set() and not self.has_live_worker:
            self.reexec()
        else:
            self.exit_now()

    def reexec(self) -> None:
        """Replace this process with a fresh one: same PID, same listening socket."""
        assert self.web is not None, "reexec() runs only after serving"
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
