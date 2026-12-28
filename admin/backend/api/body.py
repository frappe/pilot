from __future__ import annotations

import asyncio
import io
import json
from typing import IO, Any, cast

from quart import Quart, request
from werkzeug.datastructures import MultiDict
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.formparser import FormDataParser

SCOPE_KEY = "pilot.body"
UNREAD_LIMIT = 1024 * 1024
JSON_LIMIT = 8 * 1024 * 1024


class RequestBody:
    """One request's body, held at the ASGI layer until its view reads it. Quart is told the body
    is empty, so nothing reads it before the view. No more is received while UNREAD_LIMIT bytes
    wait unread, so the server pauses the client instead of filling memory."""

    def __init__(self, receive: Any, send: Any) -> None:
        self.receive_message = receive
        self.send_message = send
        self.loop = asyncio.get_running_loop()
        self.parts: list[bytes] = []
        self.unread = 0
        self.is_announced = False
        self.is_complete = False
        self.is_closed = False
        self.changed = asyncio.Event()

    async def receive(self) -> Any:
        """What Quart receives: an empty body at once, then the end of the connection."""
        if not self.is_announced:
            self.is_announced = True
            return {"type": "http.request", "body": b"", "more_body": False}

        while True:
            while self.unread >= UNREAD_LIMIT and not self.is_closed:
                await self.wait_for_change()
            message = await self.receive_message()
            if message["type"] != "http.request":
                self.close()
                return message
            self.add(message)

    def add(self, message: dict) -> None:
        """Keep a received part for the reader. A part that arrives after the close is dropped."""
        if self.is_closed:
            return
        part = message.get("body", b"")
        self.parts.append(part)
        self.unread += len(part)
        self.is_complete = not message.get("more_body", False)
        self.changed.set()

    async def send(self, message: Any) -> None:
        """Pass the response on. Nothing reads the body after the response, so stop holding the
        receiver back."""
        await self.send_message(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            self.close()

    def close(self) -> None:
        """The client left or the response is sent: wake the reader and the receiver."""
        self.is_closed = True
        self.changed.set()

    async def wait_for_change(self) -> None:
        self.changed.clear()
        await self.changed.wait()

    async def take(self) -> bytes:
        """The bytes received and not yet read. Empty at the end of the body or once closed."""
        while not self.unread and not self.is_complete and not self.is_closed:
            await self.wait_for_change()
        data, self.parts, self.unread = b"".join(self.parts), [], 0
        self.changed.set()
        return data


def install_body_reader(app: Quart) -> None:
    """Hold each HTTP request's body until its view reads it with BodyReader."""
    serve = app.asgi_app

    async def hold_body(scope, receive, send) -> None:
        if scope["type"] != "http":
            return await serve(scope, receive, send)
        body = scope[SCOPE_KEY] = RequestBody(receive, send)
        try:
            await serve(scope, body.receive, body.send)
        finally:
            body.close()

    app.asgi_app = hold_body  # type: ignore[method-assign]


class BodyReader:
    """The current request's body as a blocking file, for a sync view on its thread. A read waits
    for the event loop to receive more, and ends when the client leaves."""

    def __init__(self) -> None:
        self.body: RequestBody = cast("dict[str, Any]", request.scope)[SCOPE_KEY]
        self.received = io.BytesIO()

    def read(self, size: int = -1) -> bytes:
        """Up to `size` bytes, or the rest of the body. Empty at the end of the body."""
        if size < 0:
            return b"".join(iter(lambda: self.read(UNREAD_LIMIT), b""))
        data = self.received.read(size)
        if not data and size:
            take = asyncio.run_coroutine_threadsafe(self.body.take(), self.body.loop)
            self.received = io.BytesIO(take.result())
            data = self.received.read(size)
        return data

    def read_json(self) -> Any:
        """The JSON body, or None when the request has none or it does not parse. A body over
        JSON_LIMIT is refused."""
        if not request.is_json:
            return None
        body = b""
        while part := self.read(UNREAD_LIMIT):
            body += part
            if len(body) > JSON_LIMIT:
                raise RequestEntityTooLarge
        try:
            return json.loads(body)
        except ValueError:
            return None

    def read_form(self) -> tuple[MultiDict, MultiDict]:
        """The fields and files of a form body. Uploaded files are spooled to temporary files."""
        parser = FormDataParser(
            max_form_memory_size=request.max_form_memory_size, max_form_parts=request.max_form_parts
        )
        stream = cast("IO[bytes]", self)
        _, form, files = parser.parse(
            stream, request.mimetype, request.content_length, request.mimetype_params
        )
        return form, files
