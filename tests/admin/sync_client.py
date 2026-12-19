import asyncio
import threading
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar
from urllib.parse import quote

from a2wsgi import ASGIMiddleware
from quart import Quart
from werkzeug.test import Client

Result = TypeVar("Result")

# Characters a browser leaves unescaped in a query string.
QUERY_SAFE = "%&=+/:,;@?!$'()*-._~[]"

# One event loop for every test client, so clients do not each leave a loop thread running.
TEST_LOOP = asyncio.new_event_loop()
threading.Thread(target=TEST_LOOP.run_forever, name="test-client-loop", daemon=True).start()


class SyncApp(ASGIMiddleware):
    """A Quart app as a WSGI app, so tests drive it with Werkzeug's synchronous client. Other
    attributes, such as `config`, come from the Quart app."""

    def __init__(self, app: Quart) -> None:
        super().__init__(app, loop=TEST_LOOP)

    def __getattr__(self, name: str):
        return getattr(self.app, name)

    def __call__(self, environ, start_response):
        # a2wsgi passes the query string on as ASCII, and sets the client only with an address and a
        # port, which Flask's test client used to fill in.
        environ["QUERY_STRING"] = quote(environ.get("QUERY_STRING", "").encode("latin-1"), safe=QUERY_SAFE)
        environ.setdefault("REMOTE_ADDR", "127.0.0.1")
        environ.setdefault("REMOTE_PORT", "0")

        def start_with_titled_headers(status, headers, *rest):
            # uvicorn sends lowercase names; tests compare them as a browser shows them.
            return start_response(status, [(name.title(), value) for name, value in headers], *rest)

        return super().__call__(environ, start_with_titled_headers)


def sync_test_client(app: Quart, use_cookies: bool = True) -> Client:
    """A synchronous test client for the app."""
    return Client(SyncApp(app), use_cookies=use_cookies)


def run_async(coroutine: Coroutine[Any, Any, Result]) -> Result:
    """The result of the coroutine, run on the test loop."""
    return asyncio.run_coroutine_threadsafe(coroutine, TEST_LOOP).result()


def run_in_request(app: Quart, function: Callable[[], Result], path: str = "/") -> Result:
    """What the function returns when called inside a request to the app."""

    async def call() -> Result:
        async with app.test_request_context(path):
            return function()

    return run_async(call())
