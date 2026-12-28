from __future__ import annotations

import json
import sys
from types import ModuleType, SimpleNamespace

import pytest

from pilot.internal import request_guard

SHOP_ONLY = {
    "default": "vpn",
    "rules": [
        {
            "access": "everyone",
            "conditions": [{"field": "path", "operator": "is_or_under", "value": "/api/method/shop"}],
        }
    ],
}


class NotPermitted(Exception):
    """Stands for frappe.PermissionError."""


@pytest.fixture
def start_session(tmp_path, monkeypatch):
    """Frappe's start of a session with the check before it, for a site that opens only the method `shop`."""
    (tmp_path / "site_config.json").write_text(json.dumps({"vpn_access": SHOP_ONLY}))
    frappe, frappe_app = ModuleType("frappe"), ModuleType("frappe.app")

    def throw(message: str, error: type[Exception]) -> None:
        raise error(message)

    class HTTPRequest:
        """Signs a user in, as Frappe does for `cmd=login`."""

        def __init__(self) -> None:
            frappe.local.signed_in = True

    frappe.local = SimpleNamespace(site_path=str(tmp_path), signed_in=False)
    frappe.throw, frappe.PermissionError, frappe.app = throw, NotPermitted, frappe_app
    frappe_app.HTTPRequest = HTTPRequest
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.setitem(sys.modules, "frappe.app", frappe_app)
    request_guard.install()
    request_guard.install()

    def start(command: str | None, access: str) -> SimpleNamespace:
        frappe.local.form_dict = {"cmd": command} if command else {}
        frappe.local.request = SimpleNamespace(method="POST", headers={"X-Pilot-Access": access})
        frappe_app.HTTPRequest()
        return frappe.local

    start.local = frappe.local
    return start


@pytest.mark.parametrize("command", ["frappe.client.get_list", "login"])
def test_closed_method_is_refused_through_cmd(start_session, command: str) -> None:
    with pytest.raises(NotPermitted, match="Connect to the VPN"):
        start_session(command, "public")

    assert not start_session.local.signed_in


@pytest.mark.parametrize(
    ("command", "access"), [("frappe.client.get_list", "vpn"), ("shop", "public"), (None, "public")]
)
def test_other_requests_pass(start_session, command: str | None, access: str) -> None:
    assert start_session(command, access).signed_in
