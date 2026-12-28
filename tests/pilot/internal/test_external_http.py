from __future__ import annotations

import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest

from pilot.internal import external_http
from pilot.internal.external_http import open_external_url
from pilot.internal.validators import is_metadata_address, validate_external_url


@pytest.fixture
def server():
    """Answers /start with a redirect to the host in `target`, and records every request."""
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append((self.path, self.headers.get("Authorization"), self.headers.get("User-Agent")))
            self.send_response(302 if self.path == "/start" else 200)
            if self.path == "/start":
                self.send_header("Location", f"http://{server.target}:{server.server_port}/end")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.received = received
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield server
    server.shutdown()


@pytest.mark.parametrize(("target", "token"), [("127.0.0.1", "Bearer t"), ("localhost", None)])
def test_a_redirect_carries_the_token_only_to_the_same_host(server, target: str, token: str | None) -> None:
    server.target = target
    headers = {"Authorization": "Bearer t", "User-Agent": "pilot"}
    request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/start", headers=headers)

    with open_external_url(request, timeout=5):
        pass

    assert server.received == [("/start", "Bearer t", "pilot"), ("/end", token, "pilot")]


def test_a_name_that_resolves_to_a_link_local_address_gets_no_request(server) -> None:
    request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/end")

    with (
        patch.object(external_http, "is_metadata_address", return_value=True),
        pytest.raises(urllib.error.URLError, match="link-local"),
    ):
        open_external_url(request, timeout=5)

    assert server.received == []


def test_only_http_urls_are_opened(tmp_path) -> None:
    with pytest.raises(urllib.error.URLError, match="not supported"):
        open_external_url(urllib.request.Request(tmp_path.as_uri()), timeout=5)


@pytest.mark.parametrize(
    "host", ["169.254.169.254", "2852039166", "0xa9.0xfe.0xa9.0xfe", "::ffff:169.254.169.254"]
)
def test_every_spelling_of_a_link_local_address_is_recognised(host: str) -> None:
    assert is_metadata_address(host)


def test_the_url_check_allows_private_hosts_and_refuses_the_metadata_name() -> None:
    assert validate_external_url("http://127.0.0.1:11434") is None
    assert validate_external_url("https://10.0.0.5/hook") is None
    assert validate_external_url("http://metadata.google.internal./x")
