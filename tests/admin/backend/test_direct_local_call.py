import pytest
from flask import Flask

from admin.backend.middleware import is_direct_local_call


@pytest.mark.parametrize(
    ("peer", "headers", "expected"),
    [
        ("127.0.0.1", {}, True),
        ("::1", {}, True),
        ("::ffff:127.0.0.1", {}, True),
        ("127.0.0.1", {"X-Real-IP": "203.0.113.9"}, False),
        ("127.0.0.1", {"X-Real-IP": "127.0.0.1"}, False),
        ("127.0.0.1", {"X-Forwarded-For": "203.0.113.9"}, False),
        ("::ffff:203.0.113.9", {}, False),
        ("203.0.113.9", {}, False),
        ("", {}, False),
    ],
)
def test_only_an_unproxied_loopback_call_is_direct(peer: str, headers: dict, expected: bool) -> None:
    with Flask(__name__).test_request_context("/", headers=headers, environ_base={"REMOTE_ADDR": peer}):
        assert is_direct_local_call() is expected
