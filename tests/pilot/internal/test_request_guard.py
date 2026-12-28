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
def read_form(tmp_path, monkeypatch):
    """Frappe's form reader with the check on it, for a site that opens only the method `shop`."""
    (tmp_path / "site_config.json").write_text(json.dumps({"vpn_access": SHOP_ONLY}))
    frappe, frappe_app = ModuleType("frappe"), ModuleType("frappe.app")

    def throw(message: str, error: type[Exception]) -> None:
        raise error(message)

    def make_form_dict(request) -> None:
        frappe.local.form_dict = request.form

    frappe.local = SimpleNamespace(site_path=str(tmp_path))
    frappe.throw, frappe.PermissionError, frappe.app = throw, NotPermitted, frappe_app
    frappe_app.make_form_dict = make_form_dict
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.setitem(sys.modules, "frappe.app", frappe_app)
    request_guard.install()
    request_guard.install()
    return frappe_app.make_form_dict


def _request(command: str | None, access: str) -> SimpleNamespace:
    form = {"cmd": command} if command else {}
    return SimpleNamespace(method="POST", form=form, headers={"X-Pilot-Access": access})


def test_closed_method_is_refused_through_cmd(read_form) -> None:
    with pytest.raises(NotPermitted, match="Connect to the VPN"):
        read_form(_request("frappe.client.get_list", "public"))


@pytest.mark.parametrize(
    ("command", "access"), [("frappe.client.get_list", "vpn"), ("shop", "public"), (None, "public")]
)
def test_other_requests_pass(read_form, command: str | None, access: str) -> None:
    read_form(_request(command, access))
