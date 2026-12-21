from __future__ import annotations

import asyncio
import http.client
import logging
import os
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager

import pytest
from quart import Quart, Response, request

from pilot.core.server.daemon.web import (
    AdminApp,
    AdminThreads,
    Traffic,
    WebServer,
    adopt_socket,
    get_listening_socket,
    keep_socket_across_exec,
    pop_inherited_fds,
)


def listening_socket() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen()
    return sock


def is_open(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


stream_released = threading.Event()
stream_was_incremental: list[bool] = []


class SlowView:
    """A sync view that holds its Admin thread until released, and says which thread ran it."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.released = threading.Event()
        self.thread_name = ""

    def __call__(self) -> str:
        self.thread_name = threading.current_thread().name
        self.started.set()
        self.released.wait(timeout=5)
        return "done"


class Endless:
    """A stream that sends a chunk every 50 ms, and says when it closed."""

    def __init__(self) -> None:
        self.closed = threading.Event()

    async def chunks(self) -> AsyncIterator[bytes]:
        try:
            while True:
                yield b"tick\n"
                await asyncio.sleep(0.05)
        finally:
            self.closed.set()

    async def respond(self) -> Response:
        return Response(self.chunks(), mimetype="text/plain")


def admin_app(slow: SlowView | None = None, endless: Endless | None = None) -> Quart:
    """A Quart Admin with a sync page, a body echo, a stream, a slow sync view and an endless stream."""
    app = Quart("admin")

    @app.get("/")
    def index() -> str:
        return f"admin {request.remote_addr}"

    @app.post("/")
    async def echo() -> str | bytes:
        return await request.get_data(as_text=False)

    @app.get("/stream")
    async def stream() -> Response:
        return Response(stream_chunks(), mimetype="text/plain")

    app.add_url_rule("/slow", "slow", slow or SlowView())
    app.add_url_rule("/endless", "endless", (endless or Endless()).respond)
    return app


async def stream_chunks() -> AsyncIterator[bytes]:
    yield b"first\n"
    stream_was_incremental.append(await asyncio.to_thread(stream_released.wait, 5))
    yield b"second\n"


def read_first_chunk_and_leave(port: int) -> None:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(b"GET /endless HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        received = b""
        while b"tick" not in received:
            received += client.recv(1024)


class CreateApp:
    """create_app for a bench whose Admin is the given Quart app, and fails to load until repaired."""

    def __init__(self) -> None:
        self.app = admin_app()
        self.is_repaired = True
        self.loads = 0

    def __call__(self, bench_root):
        self.loads += 1
        if not self.is_repaired:
            raise RuntimeError("broken bench.toml")
        return self.app


@pytest.fixture
def create_app(monkeypatch: pytest.MonkeyPatch) -> CreateApp:
    create_app = CreateApp()
    monkeypatch.setattr("admin.backend.app.create_app", create_app)
    monkeypatch.setattr(
        "admin.backend.central_bootstrap.install_central_bootstrap_watcher", lambda app, bench_root: None
    )
    return create_app


def wait_for(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)


@contextmanager
def running(
    admin: AdminApp, accept_grace_seconds: float = 0.0
) -> Iterator[tuple[WebServer, threading.Thread]]:
    """Serve the Admin on a new loopback socket in a thread."""
    web = WebServer(admin, 0, 1, [])
    web.accept_grace_seconds = accept_grace_seconds
    thread = threading.Thread(target=web.serve, args=(lambda signal_number, frame: None,), daemon=True)
    thread.start()
    wait_for(lambda: web.server.started)
    try:
        yield web, thread
    finally:
        web.stop()
        thread.join(timeout=5)
        web.close_socket()


@contextmanager
def serving(admin: AdminApp) -> Iterator[int]:
    """Serve the Admin on a new loopback socket and yield its port."""
    with running(admin) as (web, _thread):
        yield web.socket.getsockname()[1]


def get(port: int, path: str = "/", headers: dict[str, str] | None = None) -> tuple[int, str]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request("GET", path, headers=headers or {})
    response = connection.getresponse()
    result = response.status, response.read().decode()
    connection.close()
    return result


def test_forwarded_for_does_not_change_the_client_address(tmp_path, create_app: CreateApp) -> None:
    forwarded = {"X-Forwarded-For": "203.0.113.9", "X-Forwarded-Proto": "https"}
    with serving(AdminApp(tmp_path, 1, Traffic())) as port:
        assert get(port, headers=forwarded) == (200, "admin 127.0.0.1")


def test_a_query_string_never_reaches_the_log(
    tmp_path, create_app: CreateApp, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with serving(AdminApp(tmp_path, 1, Traffic())) as port:
        assert get(port, "/?sid=one-time-token")[0] == 200

    assert "one-time-token" not in caplog.text


def test_the_admin_counts_each_http_request_and_ignores_other_scopes(tmp_path, create_app: CreateApp) -> None:
    create_app.is_repaired = False
    traffic = Traffic()
    admin = AdminApp(tmp_path, 1, traffic)
    sent: list[dict] = []

    async def send(message: dict) -> None:
        sent.append(message)

    asyncio.run(admin({"type": "lifespan"}, None, send))
    asyncio.run(admin({"type": "http"}, None, send))

    assert traffic.requests == 1
    assert sent[0]["status"] == 503


def test_an_admin_that_fails_to_load_answers_503_and_serves_once_repaired(
    tmp_path, create_app: CreateApp, caplog: pytest.LogCaptureFixture
) -> None:
    create_app.is_repaired = False
    admin = AdminApp(tmp_path, 1, Traffic())
    assert f"the Admin of {tmp_path} failed to load" in caplog.text and "broken bench.toml" in caplog.text

    with serving(admin) as port:
        broken = get(port)
        create_app.is_repaired = True
        too_soon = get(port)
        admin.retry_seconds = 0
        repaired = get(port)

    assert broken == too_soon == (503, "Admin Unavailable")
    assert repaired == (200, "admin 127.0.0.1")
    assert create_app.loads == 2


def test_a_stream_arrives_in_chunks(tmp_path, create_app: CreateApp) -> None:
    stream_released.clear()
    stream_was_incremental.clear()
    with serving(AdminApp(tmp_path, 1, Traffic())) as port:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        connection.request("GET", "/stream")
        response = connection.getresponse()
        first = response.readline()
        stream_released.set()
        rest = response.read()
        connection.close()

    assert (first, rest) == (b"first\n", b"second\n")
    assert stream_was_incremental == [True]


def test_a_stream_closes_once_its_client_has_gone(tmp_path, create_app: CreateApp) -> None:
    endless = Endless()
    create_app.app = admin_app(endless=endless)
    with serving(AdminApp(tmp_path, 1, Traffic())) as port:
        read_first_chunk_and_leave(port)

        assert endless.closed.wait(timeout=2)


def test_the_admin_still_serves_a_request_and_its_body(tmp_path, create_app: CreateApp) -> None:
    body = b"x" * 100_000
    with serving(AdminApp(tmp_path, 1, Traffic())) as port:
        admin = get(port)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("POST", "/", body=body, headers={"Content-Length": str(len(body))})
        echoed = connection.getresponse().read()
        connection.close()

    assert admin == (200, "admin 127.0.0.1")
    assert echoed == body


def test_a_sync_view_still_running_after_its_client_left_counts_as_running_work(
    tmp_path, create_app: CreateApp
) -> None:
    slow = SlowView()
    create_app.app = admin_app(slow=slow)
    traffic = Traffic()
    with serving(AdminApp(tmp_path, 1, traffic)) as port:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            client.sendall(b"GET /slow HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            assert slow.started.wait(timeout=5)
        wait_for(lambda: traffic.requests == 1)
        left = (traffic.in_flight, traffic.running_work, traffic.is_busy)
        slow.released.set()
        wait_for(lambda: not traffic.running_work)

    assert slow.thread_name.startswith("admin")
    assert left == (0, 1, True)
    assert not traffic.is_busy


def test_closing_the_event_loop_leaves_the_admin_work_running() -> None:
    traffic = Traffic()
    threads = AdminThreads(1, traffic)
    started, released = threading.Event(), threading.Event()

    def work() -> None:
        started.set()
        released.wait(5)

    async def start_work() -> None:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(threads)
        loop.run_in_executor(None, work)

    start = time.monotonic()
    asyncio.run(start_work())
    assert started.wait(timeout=5)

    assert time.monotonic() - start < 2
    assert traffic.running_work == 1
    released.set()
    threads.wait_for_work()
    assert traffic.running_work == 0


def test_finishing_requests_waits_at_most_the_timeout(
    tmp_path, create_app: CreateApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    released = threading.Event()
    admin = AdminApp(tmp_path, 1, Traffic())
    monkeypatch.setattr(admin.executor, "wait_for_work", lambda: released.wait(5))
    web = WebServer(admin, 0, 1, [])
    start = time.monotonic()

    web.finish_requests(0.1, threading.Event())

    assert 0.1 <= time.monotonic() - start < 2
    released.set()
    web.close_socket()


def test_finishing_requests_without_a_timeout_ends_once_stopped(
    tmp_path, create_app: CreateApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting, released, stop = threading.Event(), threading.Event(), threading.Event()
    admin = AdminApp(tmp_path, 1, Traffic())
    monkeypatch.setattr(admin.executor, "wait_for_work", lambda: waiting.set() or released.wait(10))
    web = WebServer(admin, 0, 1, [])
    threading.Thread(target=lambda: waiting.wait(5) and stop.set(), daemon=True).start()
    start = time.monotonic()

    web.finish_requests(None, stop)

    assert time.monotonic() - start < 2
    released.set()
    web.close_socket()


def test_a_connection_accepted_before_the_stop_is_answered(tmp_path, create_app: CreateApp) -> None:
    with running(AdminApp(tmp_path, 1, Traffic()), WebServer.accept_grace_seconds) as (web, _thread):
        client = socket.create_connection(("127.0.0.1", web.socket.getsockname()[1]), timeout=5)
        client.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n")
        wait_for(lambda: bool(web.server.server_state.connections))
        web.stop()
        wait_for(lambda: not web.server.servers[0].is_serving())

        client.sendall(b"Connection: close\r\n\r\n")
        response = client.recv(1024)
        client.close()

    assert response.startswith(b"HTTP/1.1 200 OK")


def test_a_forced_stop_skips_the_accept_grace(tmp_path, create_app: CreateApp) -> None:
    with running(AdminApp(tmp_path, 1, Traffic()), accept_grace_seconds=30) as (web, thread):
        web.stop(force=True)
        thread.join(timeout=5)

        assert not thread.is_alive()


def test_a_closed_socket_refuses_new_connections(tmp_path, create_app: CreateApp) -> None:
    web = WebServer(AdminApp(tmp_path, 1, Traffic()), 0, 1, [])
    port = web.socket.getsockname()[1]

    web.close_socket()

    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(("127.0.0.1", port), timeout=1)


def test_the_inherited_socket_is_matched_by_port_and_the_rest_closed() -> None:
    kept, unneeded = listening_socket(), listening_socket()
    kept_port = kept.getsockname()[1]
    kept_fd, unneeded_fd = kept.detach(), unneeded.detach()

    adopted = adopt_socket(kept_port, [kept_fd, unneeded_fd])

    assert adopted is not None and adopted.fileno() == kept_fd
    assert not is_open(unneeded_fd)
    adopted.close()


def test_an_unknown_port_adopts_the_first_inherited_socket() -> None:
    first, second = listening_socket(), listening_socket()
    first_fd, second_fd = first.detach(), second.detach()

    adopted = get_listening_socket(None, [first_fd, second_fd])

    assert adopted.fileno() == first_fd and not is_open(second_fd)
    adopted.close()
    with pytest.raises(OSError, match="no inherited socket"):
        get_listening_socket(None, [])


def test_an_inherited_descriptor_that_is_not_a_socket_is_left_alone(tmp_path) -> None:
    fd = os.open(tmp_path / "file", os.O_CREAT | os.O_WRONLY)

    assert adopt_socket(1, [fd, 999]) is None
    assert is_open(fd)
    os.close(fd)


def test_without_an_inherited_socket_on_its_port_the_server_binds_its_own(
    tmp_path, create_app: CreateApp
) -> None:
    other = listening_socket()
    other_port = other.getsockname()[1]

    web = WebServer(AdminApp(tmp_path, 1, Traffic()), 0, 1, [other.detach()])

    assert web.socket.getsockname()[1] not in (0, other_port)
    web.close_socket()


def test_systemd_descriptors_are_used_only_when_passed_to_this_process() -> None:
    passed = {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "2", "LISTEN_FDNAMES": "a:b", "HOME": "/home"}
    other = {"LISTEN_PID": "1", "LISTEN_FDS": "2"}

    assert pop_inherited_fds(passed) == [3, 4]
    assert passed == {"HOME": "/home"}
    assert pop_inherited_fds(other) == []
    assert pop_inherited_fds({}) == []


def test_the_socket_kept_across_exec_comes_back_and_wins_over_systemd(tmp_path) -> None:
    sock = listening_socket()
    other_fd = os.open(tmp_path / "file", os.O_CREAT | os.O_WRONLY)
    os.set_inheritable(other_fd, True)
    environment = {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "1"}

    keep_socket_across_exec(sock, environment)

    assert os.get_inheritable(sock.fileno())
    assert not os.get_inheritable(other_fd)
    assert pop_inherited_fds(environment) == [sock.fileno()]
    assert environment == {}
    os.close(other_fd)
    sock.close()


def test_traffic_counts_finished_requests_and_those_in_flight() -> None:
    traffic = Traffic()

    with traffic.track():
        assert (traffic.in_flight, traffic.requests) == (1, 0)

    assert (traffic.in_flight, traffic.requests) == (0, 1)
    assert traffic.idle_seconds < 1
