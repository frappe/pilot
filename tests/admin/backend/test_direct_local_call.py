import asyncio

import pytest
from quart import Quart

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
    async def check() -> bool:
        async with Quart(__name__).test_request_context("/", headers=headers | {"Remote-Addr": peer}):
            return is_direct_local_call()

    assert asyncio.run(check()) is expected
