from __future__ import annotations

import asyncio
import queue
import threading

import pytest
from quart import Quart

from admin.backend.api.body import UNREAD_LIMIT, BodyReader, install_body_reader
from admin.backend.api.requests import ApiRequest
from tests.admin.sync_client import run_async

PART = b"x" * 65536


def _app(view_read: queue.Queue | None = None, is_reading: threading.Event | None = None) -> Quart:
    app = Quart(__name__)
    install_body_reader(app)

    @app.post("/read")
    def read():
        reader = BodyReader()
        first = reader.read(1)
        if is_reading:
            is_reading.set()
        size = len(first) + len(reader.read())
        if view_read:
            view_read.put(size)
        return {"size": size}

    @app.post("/json")
    def read_json():
        return {"body": ApiRequest.get_json_body()}

    @app.post("/ignore")
    def ignore():
        return {}

    return app


class Client:
    """An ASGI client that sends body parts while the app asks for them, as uvicorn does. It sends
    `parts` of them, or goes on until the answer, and leaves once `leaves_after` is set."""

    def __init__(self, parts: int | None = None, leaves_after: threading.Event | None = None) -> None:
        self.parts, self.leaves_after = parts, leaves_after
        self.sent = 0
        self.statuses: list[int] = []
        self.is_answered = asyncio.Event()

    async def receive(self) -> dict:
        if not self.is_answered.is_set() and (self.parts is None or self.sent < self.parts):
            self.sent += 1
            return {"type": "http.request", "body": PART, "more_body": True}
        if self.leaves_after:
            await asyncio.to_thread(self.leaves_after.wait, 5)
        else:
            await self.is_answered.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: dict) -> None:
        if message["type"] == "http.response.start":
            self.statuses.append(message["status"])
        elif not message.get("more_body", False):
            self.is_answered.set()

    async def post(self, app: Quart, path: str) -> None:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"localhost")],
            "client": ("127.0.0.1", 0),
            "server": ("127.0.0.1", 80),
        }
        await asyncio.wait_for(app(scope, self.receive, self.send), 10)


def test_a_body_no_view_reads_is_not_received() -> None:
    client = Client()

    run_async(client.post(_app(), "/ignore"))

    assert client.statuses == [200]
    assert client.sent * len(PART) <= UNREAD_LIMIT + len(PART)


def test_a_reader_gets_what_arrived_before_the_client_left() -> None:
    view_read: queue.Queue = queue.Queue()
    is_reading = threading.Event()
    client = Client(parts=3, leaves_after=is_reading)

    run_async(client.post(_app(view_read, is_reading), "/read"))

    assert view_read.get(timeout=5) == 3 * len(PART)


def test_a_body_larger_than_the_limit_is_read_whole() -> None:
    size = 3 * UNREAD_LIMIT + 5

    response = _app().test_client().post("/read", data=b"x" * size)

    assert response.get_json() == {"size": size}


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b'{"name": "one"}', 200),
        (b'\xef\xbb\xbf{"name": "one"}', 200),
        (b'{"name": "\xff\xfe"}', 400),
        (b"[1]", 400),
        (b"", 400),
    ],
)
def test_a_json_body_is_an_object_or_a_malformed_request(body: bytes, status: int) -> None:
    from admin.backend.api.errors import install_api_error_handlers

    app = _app()
    install_api_error_handlers(app)

    response = app.test_client().post("/json", data=body, content_type="application/json")

    assert response.status_code == status
    assert response.get_json() == (
        {"body": {"name": "one"}}
        if status == 200
        else {"error": {"code": "malformed_request", "details": {}, "message": "Expected a JSON object."}}
    )
