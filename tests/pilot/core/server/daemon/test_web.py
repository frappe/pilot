from __future__ import annotations

import asyncio
import http.client
import logging
import os
import socket
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import pytest

from pilot.core.server.daemon.web import (
    AdminApp,
    Traffic,
    WebServer,
    adopt_socket,
    get_listening_socket,
    keep_socket_across_exec,
    pop_inherited_fds,
    until_gone,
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


def admin_app(environ, start_response):
    start_response("200 OK", [("Content-Type", "text/plain")])
    if environ["REQUEST_METHOD"] == "POST":
        return [environ["wsgi.input"].read()]
    if environ["PATH_INFO"] == "/stream":
        return stream()
    return [f"admin {environ['REMOTE_ADDR']}".encode()]


def stream() -> Iterator[bytes]:
    yield b"first\n"
    stream_was_incremental.append(stream_released.wait(timeout=5))
    yield b"second\n"


class Endless:
    """A WSGI app that streams a chunk every 50 ms until stopped, and says when its response closed."""

    def __init__(self) -> None:
        self.stopped = threading.Event()
        self.closed = threading.Event()

    def __call__(self, environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])
        return self.chunks()

    def chunks(self) -> Iterator[bytes]:
        try:
            while not self.stopped.is_set():
                yield b"tick\n"
                time.sleep(0.05)
        finally:
            self.closed.set()


def read_first_chunk_and_leave(port: int) -> None:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
        received = b""
        while b"tick" not in received:
            received += client.recv(1024)


class CreateApp:
    """create_app for a bench whose Admin is the given WSGI app, and fails to load until repaired."""

    def __init__(self) -> None:
        self.app = admin_app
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


def test_a_wsgi_stream_arrives_in_chunks(tmp_path, create_app: CreateApp) -> None:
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
    create_app.app = endless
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


class Chunks:
    def __init__(self) -> None:
        self.is_closed = False

    def __iter__(self) -> Iterator[bytes]:
        return iter([b"one", b"two", b"three"])

    def close(self) -> None:
        self.is_closed = True


def test_until_gone_stops_and_closes_the_response_once_the_client_has_gone() -> None:
    chunks, gone = Chunks(), threading.Event()
    response = until_gone(chunks, gone)

    first = next(response)
    gone.set()

    assert (first, list(response), chunks.is_closed) == (b"one", [], True)


@pytest.mark.parametrize("gone", [threading.Event(), None], ids=["client still there", "no watch"])
def test_until_gone_passes_every_chunk_while_the_client_is_there(gone: threading.Event | None) -> None:
    chunks = Chunks()

    assert list(until_gone(chunks, gone)) == [b"one", b"two", b"three"]
    assert chunks.is_closed


def test_finishing_requests_waits_at_most_the_timeout(tmp_path, create_app: CreateApp) -> None:
    released = threading.Event()
    admin = AdminApp(tmp_path, 1, Traffic())
    admin.finish_requests = lambda: released.wait(5)
    web = WebServer(admin, 0, 1, [])
    start = time.monotonic()

    web.finish_requests(0.1, threading.Event())

    assert 0.1 <= time.monotonic() - start < 2
    released.set()
    web.close_socket()


def test_finishing_requests_without_a_timeout_ends_once_stopped(tmp_path, create_app: CreateApp) -> None:
    waiting, released, stop = threading.Event(), threading.Event(), threading.Event()
    admin = AdminApp(tmp_path, 1, Traffic())
    admin.finish_requests = lambda: waiting.set() or released.wait(10)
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
