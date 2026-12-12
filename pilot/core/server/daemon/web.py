from __future__ import annotations

import asyncio
import logging
import math
import os
import socket
import threading
import time
import typing
from collections.abc import Awaitable, Callable, Iterable, Iterator, MutableMapping
from contextlib import contextmanager, suppress
from pathlib import Path

if typing.TYPE_CHECKING:
    from types import FrameType


ASGIApp = Callable[..., Awaitable[None]]

logger = logging.getLogger("pilot.daemon")

SOCKET_FDS_VARIABLE = "PILOT_DAEMON_SOCKET_FDS"
# Where a request's scope holds the event that says its client has gone.
CLIENT_GONE = "pilot.client_gone"
SYSTEMD_FIRST_FD = 3
LISTEN_BACKLOG = 2048


class Traffic:
    """The finished requests, the requests in flight, and the time of the last request."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.requests = 0
        self.in_flight = 0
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

    @property
    def idle_seconds(self) -> float:
        """Seconds since the last request finished, or since the start before the first."""
        return time.monotonic() - self.last_request


async def send_status(send: Callable, status: int, body: bytes) -> None:
    """Answer with a plain text status."""
    headers = [(b"content-type", b"text/plain"), (b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class AdminApp:
    """The bench's Admin on a pool of threads, counting each HTTP request in the traffic. While it fails
    to load it answers 503, and a request loads it again at most once every `retry_seconds`, so a
    repaired bench serves without a daemon restart."""

    retry_seconds = 10.0

    def __init__(self, bench_root: Path, threads: int, traffic: Traffic) -> None:
        self.bench_root = bench_root
        self.threads = threads
        self.traffic = traffic
        self.app: ASGIApp | None = None
        # Waits for the requests still running on threads after the server stopped.
        self.finish_requests: Callable[[], None] = lambda: None
        self.loading = threading.Lock()
        self.last_attempt = 0.0
        self.load()

    def load(self) -> None:
        """Load the Admin. A failure is logged with its traceback, and the Admin stays unloaded."""
        self.last_attempt = time.monotonic()
        try:
            from a2wsgi import WSGIMiddleware

            from admin.backend.app import create_app
            from admin.backend.central_bootstrap import install_central_bootstrap_watcher

            app = create_app(self.bench_root)
            install_central_bootstrap_watcher(app, self.bench_root)
            middleware = WSGIMiddleware(stop_when_client_gone(app), workers=self.threads)
        except Exception:
            logger.exception("the Admin of %s failed to load", self.bench_root)
            return
        self.finish_requests = middleware.executor.shutdown
        self.app = DisconnectWatch(middleware)

    @property
    def is_retry_due(self) -> bool:
        """Whether the Admin is unloaded and its last load was long enough ago."""
        return self.app is None and time.monotonic() - self.last_attempt >= self.retry_seconds

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            return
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


class DisconnectWatch:
    """Tell a threaded app when its client has gone.

    uvicorn drops what is sent on a closed connection without an error, so an event stream would run
    on and keep its thread. This sets an event in the request's scope, which `stop_when_client_gone`
    reads between two chunks."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        request = WatchedRequest(scope, receive)
        try:
            await self.app(scope, request.receive, send)
        finally:
            request.stop()


class WatchedRequest:
    """One request whose connection is watched once its body, if it has one, was read."""

    def __init__(self, scope: dict, receive: Callable) -> None:
        self.gone = scope[CLIENT_GONE] = threading.Event()
        self._receive = receive
        self.watcher: asyncio.Task | None = None
        headers = dict(scope.get("headers", []))
        self.has_body = headers.get(b"content-length", b"0") != b"0" or b"transfer-encoding" in headers
        if not self.has_body:
            self.watch()

    async def receive(self) -> dict:
        """The next message for the app. Without a body the watcher owns the connection's messages."""
        if not self.has_body:
            return {"type": "http.request", "body": b"", "more_body": False}
        message = await self._receive()
        if message["type"] == "http.disconnect":
            self.gone.set()
        elif not message.get("more_body", False):
            self.watch()
        return message

    def watch(self) -> None:
        """Wait for the disconnect, which is also what uvicorn reports when the response is complete."""
        self.watcher = asyncio.get_running_loop().create_task(self.wait_until_gone())

    async def wait_until_gone(self) -> None:
        while (await self._receive())["type"] != "http.disconnect":
            pass
        self.gone.set()

    def stop(self) -> None:
        """Stop watching; the request is over."""
        if self.watcher is not None:
            self.watcher.cancel()


def stop_when_client_gone(app: Callable) -> Callable:
    """A WSGI app whose response ends once its client has gone, as a failed write ended it under a
    server that writes from the app's own thread."""

    def guarded(environ: dict, start_response: Callable) -> Iterator[bytes]:
        gone = environ["asgi.scope"].get(CLIENT_GONE)
        return until_gone(app(environ, start_response), gone)

    return guarded


def until_gone(chunks: Iterable[bytes], gone: threading.Event | None) -> Iterator[bytes]:
    """The chunks until the event is set, closing the response either way."""
    try:
        for chunk in chunks:
            if gone is not None and gone.is_set():
                return
            yield chunk
    finally:
        close = getattr(chunks, "close", None)
        if close is not None:
            close()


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
        """Wait for the requests that outlived the drain time, for at most `timeout` seconds and only
        until `stop` is set. uvicorn drops their connections then, but an Admin request keeps its
        thread, and cutting one short can leave its work half done."""
        thread = threading.Thread(target=self.admin.finish_requests, daemon=True)
        thread.start()
        deadline = time.monotonic() + (math.inf if timeout is None else timeout)
        while thread.is_alive() and not stop.is_set() and time.monotonic() < deadline:
            thread.join(max(0.0, min(self.wait_slice_seconds, deadline - time.monotonic())))

    def close_socket(self) -> None:
        """Close this process's listening socket, which it kept for a restart in place. A socket
        systemd holds keeps queueing for the next process; one this process bound refuses at once,
        so a caller retries now and not after the drain."""
        self.socket.close()
