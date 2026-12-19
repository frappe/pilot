from quart import Quart

from tests.admin.sync_client import sync_test_client

Quart.test_client = sync_test_client  # type: ignore[assignment]
