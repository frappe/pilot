from __future__ import annotations

import asyncio
import logging
import math
import os
import socket
import threading
import time
import typing
from collections.abc import Awaitable, Callable, Iterator, MutableMapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, suppress
from pathlib import Path

if typing.TYPE_CHECKING:
    from types import FrameType


ASGIApp = Callable[..., Awaitable[None]]
Parameters = typing.ParamSpec("Parameters")
Result = typing.TypeVar("Result")

logger = logging.getLogger("pilot.daemon")

SOCKET_FDS_VARIABLE = "PILOT_DAEMON_SOCKET_FDS"
SYSTEMD_FIRST_FD = 3
LISTEN_BACKLOG = 2048


class Traffic:
    """The finished requests, the requests in flight, the work running on the Admin's threads, and the
    time of the last request."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests = 0
        self.in_flight = 0
        self.running_work = 0
        self.last_request = time.monotonic()

    @contextmanager
    def track(self) -> Iterator[None]:
        """Count one request as in flight for the block, then as finished."""
        with self._lock:
            self.in_flight += 1
        try:
            yield
        finally:
            with self._lock:
                self.in_flight -= 1
                self.requests += 1
                self.last_request = time.monotonic()

    @contextmanager
    def track_work(self) -> Iterator[None]:
        """Count one work item on an Admin thread as running for the block."""
        with self._lock:
            self.running_work += 1
        try:
            yield
        finally:
            with self._lock:
                self.running_work -= 1

    @property
    def is_busy(self) -> bool:
        """Whether a request is in flight or work runs on an Admin thread."""
        return bool(self.in_flight or self.running_work)

    @property
    def idle_seconds(self) -> float:
        """Seconds since the last request finished, or since the start before the first."""
        return time.monotonic() - self.last_request


class AdminThreads(ThreadPoolExecutor):
    """The Admin's threads, which run its sync views and stream steps as the event loop's default
    executor. Each work item counts as running in the traffic until it ends: on a disconnect Quart
    cancels the request, but a view already on a thread runs to its end."""

    def __init__(self, threads: int, traffic: Traffic) -> None:
        super().__init__(max_workers=threads, thread_name_prefix="admin")
        self.traffic = traffic

    def submit(
        self, function: Callable[Parameters, Result], /, *args: Parameters.args, **kwargs: Parameters.kwargs
    ) -> Future[Result]:
        return super().submit(self.run_work, function, *args, **kwargs)

    def run_work(
        self, function: Callable[Parameters, Result], /, *args: Parameters.args, **kwargs: Parameters.kwargs
    ) -> Result:
        """Run one work item, counted in the traffic."""
        with self.traffic.track_work():
            return function(*args, **kwargs)

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        """Take no new work, without waiting. asyncio.run calls this as it closes the event loop, where a
        wait would hold the daemon's stop; `wait_for_work` waits instead, which the daemon bounds."""
        super().shutdown(wait=False, cancel_futures=cancel_futures)

    def wait_for_work(self) -> None:
        """Take no new work, and wait for the work still queued or running."""
        super().shutdown(wait=True)


async def send_status(send: Callable, status: int, body: bytes) -> None:
    """Answer with a plain text status."""
    headers = [(b"content-type", b"text/plain"), (b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class AdminApp:
    """The bench's Quart Admin, with its sync work on the Admin's threads, counting each HTTP request in
    the traffic. While it fails to load it answers 503, and a request loads it again at most once every
    `retry_seconds`, so a repaired bench serves without a daemon restart."""

    retry_seconds = 10.0

    def __init__(self, bench_root: Path, threads: int, traffic: Traffic) -> None:
        self.bench_root = bench_root
        self.traffic = traffic
        self.executor = AdminThreads(threads, traffic)
        self.app: ASGIApp | None = None
        self.loading = threading.Lock()
        self.last_attempt = 0.0
        self.load()

    def load(self) -> None:
        """Load the Admin. A failure is logged with its traceback, and the Admin stays unloaded."""
        self.last_attempt = time.monotonic()
        try:
            from admin.backend.app import create_app
            from admin.backend.central_bootstrap import install_central_bootstrap_watcher

            app = create_app(self.bench_root)
            install_central_bootstrap_watcher(app, self.bench_root)
        except Exception:
            logger.exception("the Admin of %s failed to load", self.bench_root)
            return
        self.app = app

    @property
    def is_retry_due(self) -> bool:
        """Whether the Admin is unloaded and its last load was long enough ago."""
        return self.app is None and time.monotonic() - self.last_attempt >= self.retry_seconds

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            return
        # uvicorn owns the event loop, so each request gives it the Admin's threads.
        asyncio.get_running_loop().set_default_executor(self.executor)
        with self.traffic.track():
            await self.serve(scope, receive, send)

    async def serve(self, scope: dict, receive: Callable, send: Callable) -> None:
        """Answer one HTTP request, loading the Admin first when a retry is due."""
        # The lock keeps a second request from loading while one already does, off the event loop.
        if self.is_retry_due and self.loading.acquire(blocking=False):
            try:
                await asyncio.to_thread(self.load)
            finally:
                self.loading.release()
        if self.app is None:
            await send_status(send, 503, b"Admin Unavailable")
            return
        await self.app(scope, receive, send)


def pop_inherited_fds(environment: MutableMapping[str, str]) -> list[int]:
    """The listening descriptors kept across this process's own exec, else those systemd passed.

    The variables leave the environment, so tasks and the next exec never see them."""
    kept = environment.pop(SOCKET_FDS_VARIABLE, "")
    listen_pid = environment.pop("LISTEN_PID", "")
    listen_fds = environment.pop("LISTEN_FDS", "")
    environment.pop("LISTEN_FDNAMES", None)
    if kept:
        return [int(fd) for fd in kept.split(",")]
    if listen_pid == str(os.getpid()) and listen_fds:
        return list(range(SYSTEMD_FIRST_FD, SYSTEMD_FIRST_FD + int(listen_fds)))
    return []


def adopt_socket(port: int | None, fds: list[int]) -> socket.socket | None:
    """The inherited socket on the port, or the first one when the port is unknown. Every other
    inherited socket is closed; a descriptor that is not a socket is left alone."""
    adopted: socket.socket | None = None
    for fd in fds:
        try:
            sock = socket.socket(fileno=fd)
        except OSError as error:
            logger.warning("ignoring inherited descriptor %s: %s", fd, error)
            continue
        if adopted is None and port in (None, sock.getsockname()[1]):
            adopted = sock
        else:
            logger.info("closing an inherited socket on port %s that nothing serves", sock.getsockname()[1])
            sock.close()
    return adopted


def get_listening_socket(port: int | None, fds: list[int]) -> socket.socket:
    """The inherited socket on the port, else a new one, which needs a known port."""
    adopted = adopt_socket(port, fds)
    if adopted is not None:
        return adopted
    if port is None:
        raise OSError("no inherited socket to serve on")
    return bind_socket(port)


def bind_socket(port: int) -> socket.socket:
    """A new listening socket on the loopback port."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(LISTEN_BACKLOG)
    except OSError:
        sock.close()
        raise
    return sock


def keep_socket_across_exec(sock: socket.socket, environment: MutableMapping[str, str]) -> None:
    """Let the listening socket, and no other descriptor above 2, survive the next exec.

    Some libraries open files without close-on-exec, and they would pile up over restarts. macOS
    kills a process that closes a guarded descriptor, so the exec closes them instead."""
    fd = sock.fileno()
    os.set_inheritable(fd, True)
    environment[SOCKET_FDS_VARIABLE] = str(fd)
    for name in os.listdir("/dev/fd"):
        if int(name) > 2 and int(name) != fd:
            with suppress(OSError):
                os.set_inheritable(int(name), False)


class WebServer:
    """One uvicorn server and event loop on the Admin's listening socket."""

    # How long a connection that uvicorn accepted has to send its request before a graceful stop closes it.
    accept_grace_seconds = 0.5
    wait_slice_seconds = 0.1

    def __init__(self, admin: AdminApp, port: int | None, drain_seconds: int, fds: list[int]) -> None:
        import uvicorn

        self.admin = admin
        self.socket = get_listening_socket(port, fds)
        # The Admin trusts its own proxy list, so uvicorn must never rewrite the client
        # from X-Forwarded-For.
        config = uvicorn.Config(
            admin,
            # uvicorn's lines go through the daemon's logging, so each has a time.
            log_config=None,
            proxy_headers=False,
            lifespan="off",
            ws="none",
            server_header=False,
            # A request's query string can hold a one-time sign-in token.
            access_log=False,
            timeout_graceful_shutdown=drain_seconds,
        )
        self.server = uvicorn.Server(config)
        self.stop_as_uvicorn = self.server.shutdown
        self.server.shutdown = self.shutdown  # type: ignore[method-assign]

    def serve(self, on_signal: Callable[[int, FrameType | None], None]) -> None:
        """Serve until stopped. uvicorn sends SIGINT and SIGTERM to on_signal.

        uvicorn closes the socket it serves on, so it gets a duplicate and the original stays open
        for the next exec: connections wait in the kernel queue meanwhile."""
        self.server.handle_exit = on_signal  # type: ignore[method-assign,assignment]
        self.server.run(sockets=[self.socket.dup()])

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        """Stop accepting, wait the accept grace for the connections already accepted to send their
        request, then stop as uvicorn does. uvicorn alone closes every connection that has no request in
        progress, also one it accepted an instant earlier. A forced stop does not wait."""
        for server in self.server.servers:
            server.close()
        if not self.server.force_exit:
            await asyncio.sleep(self.accept_grace_seconds)
        await self.stop_as_uvicorn(sockets=sockets)

    def stop(self, force: bool = False) -> None:
        """Stop accepting and finish the open requests; with force, stop without waiting."""
        self.server.should_exit = True
        self.server.force_exit = self.server.force_exit or force

    def finish_requests(self, timeout: float | None, stop: threading.Event) -> None:
        """Wait for the Admin work that outlived the drain time, for at most `timeout` seconds and only
        until `stop` is set. uvicorn drops its connections then, but the work keeps its thread, and
        cutting it short can leave it half done."""
        thread = threading.Thread(target=self.admin.executor.wait_for_work, daemon=True)
        thread.start()
        deadline = time.monotonic() + (math.inf if timeout is None else timeout)
        while thread.is_alive() and not stop.is_set() and time.monotonic() < deadline:
            thread.join(max(0.0, min(self.wait_slice_seconds, deadline - time.monotonic())))

    def close_socket(self) -> None:
        """Close this process's listening socket, which it kept for a restart in place. A socket
        systemd holds keeps queueing for the next process; one this process bound refuses at once,
        so a caller retries now and not after the drain."""
        self.socket.close()
