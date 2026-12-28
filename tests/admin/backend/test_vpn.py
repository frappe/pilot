from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from jwt import PyJWKClient

from admin.backend.internal.jwks_cache import JwksCache
from admin.backend.internal.session import RevokedTokens, Session
from pilot.config import BenchConfig
from pilot.config.common import CommonConfig
from pilot.config.vpn import VpnConfig, VpnNetwork, WireGuardTunnel
from pilot.core.bench.settings import BenchSettings
from pilot.core.server import Server
from pilot.managers.nginx import NginxManager
from tests.admin.backend.test_admin_session import _client, _session_token
from tests.admin.backend.test_jwks import AUDIENCE, JWKS_URL, _jwks_document, _mint

KEY = "S" * 43 + "="
# What nginx adds to a request that it forwards.
VISITOR = {"X-Real-IP": "203.0.113.9", "X-Forwarded-For": "203.0.113.9", "X-Pilot-Access": "public"}
VPN_DEVICE = {**VISITOR, "X-Pilot-Access": "vpn"}
RULES = {
    "default": "vpn",
    "rules": [
        {
            "name": "Shop",
            "access": "everyone",
            "enabled": True,
            "conditions": [{"field": "path", "operator": "is_or_under", "value": "/shop"}],
        }
    ],
}


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    """A signed-in client of a production bench with one site, on a host with a VPN."""
    client = _client(tmp_path)
    path = tmp_path / "benches" / "current"
    (path / "sites" / "erp.test").mkdir(parents=True)
    (path / "sites" / "erp.test" / "site_config.json").write_text("{}")
    with BenchConfig.open(path) as config:
        config.production.enabled, config.production.process_manager = True, "systemd"
        config.admin.domain = "pilot.test"
    tunnel = WireGuardTunnel("Home", "10.8.0.12", KEY, KEY, "192.0.2.1:51820", ["10.8.0.0/24"])
    with CommonConfig.open(path.parent) as common:
        common.jwks_url, common.jwks_audience = JWKS_URL, AUDIENCE
        common.vpn = VpnConfig(networks=[VpnNetwork("Office", "198.51.100.7/32")], wireguard=tunnel)
    monkeypatch.setattr(Server, "root", tmp_path)
    monkeypatch.setattr(PyJWKClient, "fetch_data", lambda self: _jwks_document())
    JwksCache._refreshing.clear()
    JwksCache._last_forced_fetch.clear()
    Session._staged_jwks_configs.clear()
    client.set_cookie("sid", _session_token(tmp_path))
    with (
        patch.object(NginxManager, "apply_config"),
        patch.object(BenchSettings, "regenerate_configs"),
        patch.object(BenchSettings, "restart_running_workload"),
    ):
        yield client


def _close_pilot(client):
    return client.put("/api/v1/vpn/pilot", json={"is_vpn_only": True}, headers=VPN_DEVICE)


def test_private_key_never_leaves_the_server(client) -> None:
    response = client.get("/api/v1/vpn", headers=VISITOR)

    assert response.get_json()["wireguard"]["name"] == "Home"
    assert KEY not in response.get_data(as_text=True)


def test_saved_ports_come_back(client) -> None:
    with patch("pilot.managers.wireguard.WireGuardClient.start"):
        response = client.put("/api/v1/vpn/wireguard/ports", json={"ports": [22, 443]}, headers=VISITOR)
        refused = client.put("/api/v1/vpn/wireguard/ports", json={"ports": "all"}, headers=VISITOR)

    assert (response.status_code, refused.status_code) == (200, 422)
    assert client.get("/api/v1/vpn", headers=VISITOR).get_json()["wireguard"]["ports"] == [22, 443]


def test_saved_rules_come_back(client) -> None:
    assert client.put("/api/v1/sites/erp.test/vpn-access", json=RULES, headers=VISITOR).status_code == 200

    body = client.get("/api/v1/sites/erp.test/vpn-access", headers=VISITOR).get_json()
    assert {"default": body["default"], "rules": body["rules"]} == RULES


def test_rules_are_tested_without_a_save(client, tmp_path: Path) -> None:
    def decide(path: str) -> dict:
        body = {"method": "GET", "path": path, "rules": RULES}
        return client.post("/api/v1/sites/erp.test/vpn-access/test", json=body, headers=VISITOR).get_json()

    assert decide("/%73hop?x=1") == {"access": "everyone", "rule": 0}
    assert decide("/desk") == {"access": "vpn", "rule": None}
    site_config = tmp_path / "benches" / "current" / "sites" / "erp.test" / "site_config.json"
    assert json.loads(site_config.read_text()) == {}


def test_site_token_cannot_open_its_site(client, tmp_path: Path) -> None:
    client.put("/api/v1/sites/erp.test/vpn-access", json={"default": "vpn", "rules": []}, headers=VISITOR)
    client.set_cookie("sid", _session_token(tmp_path, scope="site", site="erp.test"))
    everyone = {"default": "everyone", "rules": []}

    response = client.put("/api/v1/sites/erp.test/vpn-access", json=everyone, headers=VISITOR)

    assert response.status_code in (401, 403)
    client.set_cookie("sid", _session_token(tmp_path))
    body = client.get("/api/v1/sites/erp.test/vpn-access", headers=VISITOR).get_json()
    assert body["default"] == "vpn"


def test_last_vpn_in_use_names_its_users(client) -> None:
    client.put("/api/v1/sites/erp.test/vpn-access", json=RULES, headers=VISITOR)
    with patch("pilot.managers.wireguard.WireGuardClient.stop"):
        client.delete("/api/v1/vpn/wireguard", headers=VISITOR)
        response = client.delete("/api/v1/vpn/networks/198.51.100.7/32", headers=VISITOR)

    assert response.status_code == 409
    assert response.get_json()["error"]["details"] == {"users": ["erp.test"]}


def test_visitor_cannot_lock_themselves_out(client) -> None:
    response = client.put("/api/v1/vpn/pilot", json={"is_vpn_only": True}, headers=VISITOR)

    assert response.status_code == 409
    assert client.get("/api/v1/vpn", headers=VISITOR).status_code == 200


@pytest.mark.parametrize("path", ["/api/v1/vpn", "/api/v1/bootstrap", "/api/v1/auth/session"])
def test_closed_pilot_answers_only_the_vpn(client, tmp_path: Path, path: str) -> None:
    assert _close_pilot(client).status_code == 200
    # nginx lets every bearer token pass, also one that this bench signed.
    own_token = {**VISITOR, "Authorization": f"Bearer {_session_token(tmp_path)}"}

    assert client.get(path, headers=VISITOR).status_code == 403
    assert client.get(path, headers=own_token).status_code == 403
    assert client.get(path, headers=VPN_DEVICE).status_code == 200


def test_central_still_reaches_a_closed_pilot(client) -> None:
    _close_pilot(client)
    client.delete_cookie("sid")

    def status(token: str) -> int:
        return client.get("/api/v1/vpn", headers={**VISITOR, "Authorization": f"Bearer {token}"}).status_code

    assert status(_mint()) == 200
    revoked = _mint(jti="revoked")
    bench = Server().bench("current")
    RevokedTokens(bench).add("revoked", int(time.time()) + 300)
    headers = {**VISITOR, "Authorization": f"Bearer {revoked}"}
    assert client.get("/api/v1/bootstrap", headers=headers).status_code == 403
    assert status(_mint(aud="another-bench")) == 403


def test_health_stays_open_for_monitoring(client) -> None:
    _close_pilot(client)

    assert client.get("/api/v1/health", headers=VISITOR).status_code == 200
