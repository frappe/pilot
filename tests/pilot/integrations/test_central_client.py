from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest

from pilot.config import (
    AppConfig,
    BenchConfig,
    MariaDBConfig,
    RedisConfig,
    WorkerConfig,
    WorkerGroup,
)
from pilot.core.bench import Bench
from pilot.integrations.central import CentralClient, CentralClientError


def _bench(root: Path, name: str = "b1") -> Bench:
    bench_dir = root / "benches" / name
    bench_dir.mkdir(parents=True, exist_ok=True)
    config = BenchConfig(
        name=name,
        python_version="3.14",
        apps=[AppConfig(name="frappe", repo="https://github.com/frappe/frappe", branch="version-16")],
        mariadb=MariaDBConfig(root_password="root"),
        redis=RedisConfig(cache_port=13000, queue_port=11000),
        workers=WorkerConfig(groups=[WorkerGroup(queues=["default"], count=1)]),
    )
    bench = Bench(config, bench_dir)
    bench.create_directories()
    config.write(bench_dir)
    return bench


_STAGED: dict[str, str] = {}


@pytest.fixture(autouse=True)
def staged_metadata():
    """Metadata owns the endpoint and token, so every test stands one in."""
    _STAGED.clear()
    with patch(
        "pilot.integrations.central.metadata.InstanceMetadata.get_credentials",
        side_effect=lambda *_, **__: dict(_STAGED) or None,
    ):
        yield


def _stage_credentials(endpoint: str, token: str) -> None:
    _STAGED.update(
        central_endpoint=endpoint,
        central_auth_token=token,
        jwks_url="https://central.test/jwks",
        jwks_audience_id="vm-1",
    )


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode()

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc) -> bool:
        return False


def test_client_reads_and_strips_endpoint() -> None:
    _stage_credentials("https://central.test/", "tok")
    assert CentralClient()._credentials() == ("https://central.test", "tok")


def test_client_raises_when_metadata_has_no_credential() -> None:
    with pytest.raises(CentralClientError, match="instance metadata"):
        CentralClient()._credentials()


def test_an_unwrapped_response_comes_back_whole() -> None:
    _stage_credentials("https://central.test/", "tok-9")
    captured: dict = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["headers"] = dict(request.headers)
        return _FakeResponse({"ok": True, "team": "TEAM-1"})

    with patch("pilot.integrations.central.client.urllib.request.urlopen", side_effect=fake_urlopen):
        result = CentralClient().forward("central.api.pilot.heartbeat", "GET")

    assert result == {"ok": True, "team": "TEAM-1"}
    assert captured["url"] == "https://central.test/api/method/central.api.pilot.heartbeat"
    assert "tok-9" in captured["headers"].values()


def test_forward_unwraps_message_and_targets_method_path() -> None:
    _stage_credentials("https://central.test", "tok-7")
    captured: dict = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["method"] = request.method
        captured["body"] = request.data
        captured["headers"] = dict(request.headers)
        return _FakeResponse({"message": {"currency": "INR"}})

    with patch("pilot.integrations.central.client.urllib.request.urlopen", side_effect=fake_urlopen):
        result = CentralClient().forward(
            "central.billing.api.billing_api.change_plan", "POST", {"plan": "biz"}
        )

    assert result == {"currency": "INR"}
    # Cloudflare refuses urllib's default User-Agent before the call reaches Central.
    assert captured["headers"]["User-agent"] == "pilot"
    assert captured["url"] == "https://central.test/api/method/central.billing.api.billing_api.change_plan"
    assert captured["method"] == "POST"
    assert json.loads(captured["body"]) == {"plan": "biz"}
    assert "tok-7" in captured["headers"].values()


def test_forward_sends_the_query_on_a_get() -> None:
    _stage_credentials("https://central.test", "tok-7")
    captured: dict = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        return _FakeResponse({"message": []})

    with patch("pilot.integrations.central.client.urllib.request.urlopen", side_effect=fake_urlopen):
        CentralClient().forward(
            "central.billing.api.billing_api.get_payment_gateways", "GET", query={"in_app_card": "1"}
        )

    assert captured["url"] == (
        "https://central.test/api/method/central.billing.api.billing_api.get_payment_gateways?in_app_card=1"
    )


def test_datum_token_unwraps_message_and_targets_method_path() -> None:
    _stage_credentials("https://central.test", "tok-8")
    captured: dict = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["method"] = request.method
        return _FakeResponse({"message": {"token": "jwt-123", "expires_in": 604800, "resource_id": "vm-1"}})

    with patch("pilot.integrations.central.client.urllib.request.urlopen", side_effect=fake_urlopen):
        result = CentralClient().datum_token()

    assert result["token"] == "jwt-123"
    assert result["resource_id"] == "vm-1"
    assert captured["url"] == "https://central.test/api/method/central.api.pilot.datum_token"
    assert captured["method"] == "GET"


def test_notify_central_sends_the_event_as_centrals_event_type() -> None:
    """Central's report_pilot_event requires ``event_type``; an ``event`` key fails the call."""
    _stage_credentials("https://central.test", "tok-9")
    captured: dict = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["method"] = request.method
        captured["body"] = json.loads(request.data.decode())
        return _FakeResponse({"message": {"created": True}})

    with patch("pilot.integrations.central.client.urllib.request.urlopen", side_effect=fake_urlopen):
        CentralClient().notify_central(
            "backup_failure", "b1: disk full", {"bench": "b1"}, reference_name="b1"
        )

    assert captured["url"] == "https://central.test/api/method/central.notification.api.report_pilot_event"
    assert captured["method"] == "POST"
    assert captured["body"] == {
        "event_type": "backup_failure",
        "message": "b1: disk full",
        "context": {"bench": "b1"},
        "reference_name": "b1",
    }


def test_notify_central_names_the_reference_doctype_when_given() -> None:
    _stage_credentials("https://central.test", "tok-9")
    captured: dict = {}

    def fake_urlopen(request, timeout=None):
        captured["body"] = json.loads(request.data.decode())
        return _FakeResponse({"message": {"created": True}})

    with patch("pilot.integrations.central.client.urllib.request.urlopen", side_effect=fake_urlopen):
        CentralClient().notify_central(
            "site_unavailable", "Health check failed", reference_name="a.test", reference_doctype="Site"
        )

    assert captured["body"]["reference_doctype"] == "Site"
    assert captured["body"]["reference_name"] == "a.test"


def test_a_non_json_response_is_wrapped() -> None:
    _stage_credentials("https://central.test", "tok")

    class _HtmlResponse:
        def read(self) -> bytes:
            return b"<html><body>502 Bad Gateway</body></html>"

        def __enter__(self) -> "_HtmlResponse":
            return self

        def __exit__(self, *exc) -> bool:
            return False

    with (
        patch("pilot.integrations.central.client.urllib.request.urlopen", return_value=_HtmlResponse()),
        pytest.raises(CentralClientError),
    ):
        CentralClient().forward("central.api.pilot.heartbeat", "GET")


def _app_client(bench_root: Path, central: bool = True):
    from admin.backend.app import create_app
    from admin.backend.internal.session import Session
    from pilot.config.common import CommonConfig

    (bench_root / "sites" / "s1.localhost").mkdir(parents=True, exist_ok=True)
    (bench_root / "sites" / "s1.localhost" / "site_config.json").write_text("{}")
    (bench_root / "bench.toml").write_text(
        BenchConfig.from_flat(bench_root.name, {"admin_enabled": True, "admin_password": "secret"}).dumps()
    )
    with CommonConfig.open(bench_root.parent) as common:
        common.central.enabled = central
    app = create_app(bench_root)
    app.config["TESTING"] = True
    client = app.test_client()
    client.set_cookie("sid", Session(Bench(bench_root)).issue_session_token()[0])
    return client


def test_proxy_forwards_allowlisted_billing_method(tmp_path: Path) -> None:
    client = _app_client(tmp_path / "bench")
    with patch(
        "admin.backend.api.v1.sites.central.CentralClient.forward",
        return_value={"currency": "INR"},
    ) as forward:
        response = client.get(
            "/api/v1/sites/s1.localhost/central/central.billing.api.billing_api.get_billing_summary"
        )

    assert response.status_code == 200
    assert response.get_json() == {"currency": "INR"}
    assert forward.call_args.args[0] == "central.billing.api.billing_api.get_billing_summary"
    assert forward.call_args.args[1] == "GET"


def test_proxy_asks_central_for_an_in_app_card_gateway_list(tmp_path: Path) -> None:
    client = _app_client(tmp_path / "bench")
    with patch("admin.backend.api.v1.sites.central.CentralClient.forward", return_value=[]) as forward:
        response = client.get(
            "/api/v1/sites/s1.localhost/central/central.billing.api.billing_api.get_payment_gateways"
        )

    assert response.status_code == 200
    assert forward.call_args.args[3] == {"in_app_card": "1"}


def test_proxy_sends_no_query_for_other_methods(tmp_path: Path) -> None:
    client = _app_client(tmp_path / "bench")
    with patch("admin.backend.api.v1.sites.central.CentralClient.forward", return_value={}) as forward:
        client.get(
            "/api/v1/sites/s1.localhost/central/central.billing.api.billing_api.get_billing_summary?x=1"
        )

    assert forward.call_args.args[3] is None


def test_proxy_answers_at_once_on_a_server_without_central(tmp_path: Path) -> None:
    from admin.backend.api.v1.sites.central import NOT_CONNECTED_MESSAGE

    client = _app_client(tmp_path / "bench", central=False)
    with patch("admin.backend.api.v1.sites.central.CentralClient.forward") as forward:
        response = client.get(
            "/api/v1/sites/s1.localhost/central/central.billing.api.billing_api.get_billing_summary"
        )

    assert response.status_code == 503
    assert response.get_json()["error"]["message"] == NOT_CONNECTED_MESSAGE
    forward.assert_not_called()


def test_cloud_settings_matches_the_not_connected_message() -> None:
    from admin.backend.api.v1.sites.central import NOT_CONNECTED_MESSAGE

    request_ts = Path(__file__).parents[3] / "admin/frontend/cloud-sdk/src/request.ts"
    assert f"'{NOT_CONNECTED_MESSAGE}'" in request_ts.read_text()


def test_proxy_names_the_authorized_site_to_central(tmp_path: Path) -> None:
    client = _app_client(tmp_path / "bench")
    _stage_credentials("https://central.test", "tok")
    with patch(
        "pilot.integrations.central.client.urllib.request.urlopen",
        return_value=_FakeResponse({"message": None}),
    ) as urlopen:
        response = client.post(
            "/api/v1/sites/s1.localhost/central/central.api.oauth.disconnect",
            json={"provider": "quickbooks", "account_id": "1", "site": "s2.localhost"},
            headers={"X-Pilot-Site": "s2.localhost"},
        )

    assert response.status_code == 200
    assert urlopen.call_args.args[0].get_header("X-pilot-site") == "s1.localhost"
    assert urlopen.call_args.kwargs["timeout"] == 28


def test_a_call_for_the_server_names_no_site() -> None:
    _stage_credentials("https://central.test", "tok")
    with patch(
        "pilot.integrations.central.client.urllib.request.urlopen",
        return_value=_FakeResponse({"message": None}),
    ) as urlopen:
        CentralClient().forward("central.api.pilot.heartbeat", "GET")

    assert not urlopen.call_args.args[0].has_header("X-pilot-site")


def test_proxy_forwards_a_team_identity_token_request(tmp_path: Path) -> None:
    client = _app_client(tmp_path / "bench")
    method = "central.api.pilot.get_team_identity_token"
    body = {"audience": "https://relay.example.test"}
    with patch(
        "admin.backend.api.v1.sites.central.CentralClient.forward", return_value={"token": "t"}
    ) as forward:
        response = client.post(f"/api/v1/sites/s1.localhost/central/{method}", json=body)

    assert response.status_code == 200
    forward.assert_called_once_with(
        method, "POST", body, None, site="s1.localhost", timeout=10, site_key=None
    )


@pytest.mark.parametrize(
    ("method", "timeout"),
    [
        ("central.api.email_oauth.get_active_providers", 10),
        ("central.api.email_oauth.start", 10),
        ("central.api.email_oauth.relay_token", 10),
        ("central.api.oauth.get_active_providers", 28),
        ("central.api.oauth.start", 28),
        ("central.api.oauth.relay_token", 28),
        ("central.api.oauth.relay_revoke", 28),
        ("central.api.oauth.disconnect", 28),
    ],
)
def test_proxy_forwards_the_account_connect_calls(tmp_path: Path, method: str, timeout: int) -> None:
    client = _app_client(tmp_path / "bench")
    body = {"provider": "microsoft", "state": "s1"}
    with patch(
        "admin.backend.api.v1.sites.central.CentralClient.forward", return_value={"ok": True}
    ) as forward:
        response = client.post(f"/api/v1/sites/s1.localhost/central/{method}", json=body)

    assert response.status_code == 200
    forward.assert_called_once_with(
        method, "POST", body, None, site="s1.localhost", timeout=timeout, site_key=None
    )


@pytest.mark.parametrize("providers", [["microsoft", "yandex"], []])
def test_proxy_returns_the_active_providers_list(tmp_path: Path, providers: list[str]) -> None:
    client = _app_client(tmp_path / "bench")
    method = "central.api.email_oauth.get_active_providers"
    with patch("admin.backend.api.v1.sites.central.CentralClient.forward", return_value=providers) as forward:
        response = client.post(f"/api/v1/sites/s1.localhost/central/{method}", json={})

    assert response.status_code == 200
    assert response.get_json() == providers
    forward.assert_called_once_with(method, "POST", {}, None, site="s1.localhost", timeout=10, site_key=None)


@pytest.mark.parametrize("module", ["email_oauth", "oauth"])
def test_proxy_rejects_the_provider_callback(tmp_path: Path, module: str) -> None:
    # the browser goes to Central's callback directly; a site never calls it
    client = _app_client(tmp_path / "bench")
    with patch("admin.backend.api.v1.sites.central.CentralClient.forward") as forward:
        response = client.get(f"/api/v1/sites/s1.localhost/central/central.api.{module}.callback")

    assert response.status_code == 403
    forward.assert_not_called()


def test_proxy_rejects_non_allowlisted_method(tmp_path: Path) -> None:
    client = _app_client(tmp_path / "bench")
    with patch("admin.backend.api.v1.sites.central.CentralClient.forward") as forward:
        response = client.get("/api/v1/sites/s1.localhost/central/central.api.teams.delete_team")

    assert response.status_code == 403
    forward.assert_not_called()


def test_account_url_returns_the_endpoint_from_metadata(tmp_path: Path) -> None:
    client = _app_client(tmp_path / "bench")
    _stage_credentials("https://central.test/", "tok")

    response = client.get("/api/v1/sites/s1.localhost/account-url")

    assert response.status_code == 200
    assert response.get_json() == {
        "url": "https://central.test",
        "billing": "https://central.test/dashboard/billing",
        "invoices": "https://central.test/dashboard/billing/invoices",
        "change_plan": "https://central.test/dashboard/servers?pilot=vm-1&action=resize",
        "server": "https://central.test/api/method/central.api.sso.open_bench?pilot=vm-1",
        "end_subscription": "https://central.test/dashboard/servers?pilot=vm-1&action=terminate",
    }


def test_account_url_requires_a_staged_credential(tmp_path: Path) -> None:
    client = _app_client(tmp_path / "bench")

    response = client.get("/api/v1/sites/s1.localhost/account-url")

    assert response.status_code == 503
    assert response.get_json()["error"]["code"] == "central_not_configured"


def _http_error(code: int, body: bytes) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://central.test/x", code, "err", {}, io.BytesIO(body))


def test_rejection_surfaces_centrals_own_message() -> None:
    """Central validates billing input; reporting only the status code would strand
    the user with an unactionable "HTTP 417"."""
    _stage_credentials("https://central.test", "tok")
    body = json.dumps(
        {
            "exception": "frappe.exceptions.ValidationError: 'MH' is not a recognised Indian state.",
            "_server_messages": json.dumps(
                [json.dumps({"message": "'MH' is not a recognised Indian state."})]
            ),
        }
    ).encode()

    with (
        patch(
            "pilot.integrations.central.client.urllib.request.urlopen",
            side_effect=_http_error(417, body),
        ),
        pytest.raises(CentralClientError) as excinfo,
    ):
        CentralClient().forward("central.billing.api.billing_api.save_billing_profile", "POST", {})

    assert str(excinfo.value) == "'MH' is not a recognised Indian state."
    assert excinfo.value.status_code == 417


def test_rejection_without_a_message_falls_back_to_the_status() -> None:
    _stage_credentials("https://central.test", "tok")

    with (
        patch(
            "pilot.integrations.central.client.urllib.request.urlopen",
            side_effect=_http_error(403, b"<html>nope</html>"),
        ),
        pytest.raises(CentralClientError) as excinfo,
    ):
        CentralClient().forward("central.billing.api.billing_api.save_billing_profile", "POST", {})

    assert str(excinfo.value) == "Frappe Cloud returned HTTP 403."
    assert excinfo.value.status_code == 403


def test_a_plain_text_rejection_keeps_its_body() -> None:
    """A block in front of Central, such as Cloudflare's, must name itself, not read as a bare 403."""
    _stage_credentials("https://central.test", "tok")

    with (
        patch(
            "pilot.integrations.central.client.urllib.request.urlopen",
            side_effect=_http_error(403, b"error code: 1010\n"),
        ),
        pytest.raises(CentralClientError) as excinfo,
    ):
        CentralClient().forward("central.billing.api.billing_api.get_billing_summary", "GET")

    assert str(excinfo.value) == "Frappe Cloud returned HTTP 403: error code: 1010"
    assert excinfo.value.status_code == 403


def test_unreachable_central_has_no_status_code() -> None:
    _stage_credentials("https://central.test", "tok")

    with (
        patch(
            "pilot.integrations.central.client.urllib.request.urlopen",
            side_effect=urllib.error.URLError("connection refused"),
        ),
        pytest.raises(CentralClientError) as excinfo,
    ):
        CentralClient().forward("central.api.pilot.heartbeat", "GET")

    assert excinfo.value.status_code is None


def test_proxy_relays_a_central_rejection_instead_of_a_502(tmp_path: Path) -> None:
    """A rejection is the caller's problem to show; only an outage is a 502."""
    client = _app_client(tmp_path / "bench")
    with patch(
        "admin.backend.api.v1.sites.central.CentralClient.forward",
        side_effect=CentralClientError("Pick a state from the list.", status_code=417),
    ):
        response = client.post(
            "/api/v1/sites/s1.localhost/central/central.billing.api.billing_api.save_billing_profile",
            json={"state": "MH"},
        )

    assert response.status_code == 417
    body = response.get_json()["error"]
    assert body["code"] == "central_rejected"
    assert body["message"] == "Pick a state from the list."


def test_proxy_still_reports_an_outage_as_unreachable(tmp_path: Path) -> None:
    client = _app_client(tmp_path / "bench")
    with patch(
        "admin.backend.api.v1.sites.central.CentralClient.forward",
        side_effect=CentralClientError("Cannot reach Central"),
    ):
        response = client.post(
            "/api/v1/sites/s1.localhost/central/central.billing.api.billing_api.save_billing_profile",
            json={},
        )

    assert response.status_code == 502
    assert response.get_json()["error"]["code"] == "central_unreachable"


@pytest.mark.parametrize(
    "method, command, fields",
    [
        (
            "save_billing_profile",
            "frappe.integrations.frappe_providers.cloud_settings.save_billing_profile",
            {"legal_name": "Acme"},
        ),
        (
            "confirm_payment_method",
            "frappe.integrations.frappe_providers.cloud_settings.confirm_payment_method",
            {"payment_method": "pm-1"},
        ),
        ("save_billing_profile", "frappe.client.delete", {"legal_name": "Acme"}),
    ],
)
def test_proxy_body_cannot_override_the_allowlisted_method(tmp_path: Path, method, command, fields) -> None:
    client = _app_client(tmp_path / "bench")
    _stage_credentials("https://central.test", "tok")
    method_path = f"central.billing.api.billing_api.{method}"

    with patch(
        "pilot.integrations.central.client.urllib.request.urlopen",
        return_value=_FakeResponse({"message": {"saved": True}}),
    ) as urlopen:
        response = client.post(
            f"/api/v1/sites/s1.localhost/central/{method_path}",
            json={"cmd": command, **fields},
        )

    assert response.status_code == 200
    request = urlopen.call_args.args[0]
    assert request.full_url == f"https://central.test/api/method/{method_path}"
    assert json.loads(request.data) == fields


@pytest.mark.parametrize("body", [[], ["cmd"], "not an object", 42, True])
def test_proxy_rejects_non_object_body(tmp_path: Path, body) -> None:
    client = _app_client(tmp_path / "bench")
    with patch("admin.backend.api.v1.sites.central.CentralClient.forward", return_value={}) as forward:
        response = client.post(
            "/api/v1/sites/s1.localhost/central/central.billing.api.billing_api.save_billing_profile",
            json=body,
        )

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "malformed_body"
    assert response.get_json()["error"]["message"] == "Request body must be a JSON object."
    forward.assert_not_called()


def test_each_call_is_recorded_for_the_monitor() -> None:
    """The monitor counts these records and sends the counts to Datum."""
    from pilot.config.monitor import get_central_request_log

    _stage_credentials("https://central.test", "token")
    refused = urllib.error.HTTPError("https://central.test", 503, "down", {}, io.BytesIO(b"{}"))
    with (
        patch("pilot.integrations.central.client.urllib.request.urlopen", side_effect=refused),
        pytest.raises(CentralClientError),
    ):
        CentralClient().notify_central("site_down", "a.example.com is down")

    [record] = get_central_request_log().read_newest_first()
    assert (record["method"], record["result"]) == ("report_pilot_event", "failed")


def _write_site_config(bench_root: Path, site: str, database: str) -> None:
    (bench_root / "sites" / site).mkdir(parents=True, exist_ok=True)
    (bench_root / "sites" / site / "site_config.json").write_text(json.dumps({"db_name": database}))


def test_proxy_sends_the_site_key(tmp_path: Path) -> None:
    from pilot.integrations.central.client import get_site_key

    bench_root = tmp_path / "bench"
    client = _app_client(bench_root)
    _write_site_config(bench_root, "s1.localhost", "_a1")
    _stage_credentials("https://central.test", "tok")
    with patch(
        "pilot.integrations.central.client.urllib.request.urlopen",
        return_value=_FakeResponse({"message": None}),
    ) as urlopen:
        response = client.post(
            "/api/v1/sites/s1.localhost/central/central.api.oauth.disconnect",
            json={"provider": "quickbooks", "account_id": "1"},
            headers={"X-Pilot-Site-Key": "forged"},
        )

    assert response.status_code == 200
    sent = urlopen.call_args.args[0].get_header("X-pilot-site-key")
    assert sent == get_site_key(bench_root / "sites", "s1.localhost")
    assert sent != "forged"


def test_site_key_survives_a_rename_but_not_a_copy(tmp_path: Path) -> None:
    from pilot.integrations.central.client import get_site_key

    sites = tmp_path / "sites"
    _write_site_config(tmp_path, "old.localhost", "_a1")
    _write_site_config(tmp_path, "new.localhost", "_a1")  # renamed: same database
    _write_site_config(tmp_path, "copy.localhost", "_b2")  # a copy gets a new database

    assert get_site_key(sites, "old.localhost") == get_site_key(sites, "new.localhost")
    assert get_site_key(sites, "copy.localhost") != get_site_key(sites, "old.localhost")
    assert "_a1" not in get_site_key(sites, "old.localhost")
    assert get_site_key(sites, "missing.localhost") is None


def test_a_site_with_no_key_sends_no_key_header(tmp_path: Path) -> None:
    client = _app_client(tmp_path / "bench")
    _stage_credentials("https://central.test", "tok")
    with patch(
        "pilot.integrations.central.client.urllib.request.urlopen",
        return_value=_FakeResponse({"message": None}),
    ) as urlopen:
        client.post("/api/v1/sites/s1.localhost/central/central.api.oauth.get_active_providers", json={})

    assert urlopen.call_args.args[0].get_header("X-pilot-site") == "s1.localhost"
    assert not urlopen.call_args.args[0].has_header("X-pilot-site-key")


def test_proxy_refuses_the_old_name_a_rename_leaves(tmp_path: Path) -> None:
    """A rename leaves the old name as a symlink to the new folder for a while. The token check
    refuses it, so the proxy must not send the new site's key under the old name."""
    from admin.backend.internal.session import Session
    from pilot.integrations.central.client import get_site_key

    bench_root = tmp_path / "bench"
    client = _app_client(bench_root)
    _write_site_config(bench_root, "new.localhost", "_a1")
    (bench_root / "sites" / "old.localhost").symlink_to("new.localhost")
    token = Session(Bench(bench_root)).issue_site_token("old.localhost")
    with patch("admin.backend.api.v1.sites.central.CentralClient.forward", return_value={}) as forward:
        response = client.post(
            "/api/v1/sites/old.localhost/central/central.api.oauth.relay_token",
            json={},
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 404
    assert response.get_json()["error"]["code"] == "site_not_found"
    forward.assert_not_called()
    assert get_site_key(bench_root / "sites", "old.localhost") is None


def test_proxy_refuses_a_site_the_bench_does_not_have(tmp_path: Path) -> None:
    client = _app_client(tmp_path / "bench")
    with patch("admin.backend.api.v1.sites.central.CentralClient.forward", return_value={}) as forward:
        response = client.post(
            "/api/v1/sites/missing.localhost/central/central.api.oauth.relay_token", json={}
        )

    assert response.status_code == 404
    assert response.get_json()["error"]["code"] == "site_not_found"
    forward.assert_not_called()


def test_proxy_forwards_a_real_site_with_its_own_key(tmp_path: Path) -> None:
    from pilot.integrations.central.client import get_site_key

    bench_root = tmp_path / "bench"
    client = _app_client(bench_root)
    _write_site_config(bench_root, "s1.localhost", "_a1")
    _write_site_config(bench_root, "s2.localhost", "_b2")
    with patch("admin.backend.api.v1.sites.central.CentralClient.forward", return_value={}) as forward:
        response = client.post("/api/v1/sites/s1.localhost/central/central.api.oauth.relay_token", json={})

    assert response.status_code == 200
    key = get_site_key(bench_root / "sites", "s1.localhost")
    assert key is not None
    assert key != get_site_key(bench_root / "sites", "s2.localhost")
    assert forward.call_args.kwargs["site"] == "s1.localhost"
    assert forward.call_args.kwargs["site_key"] == key
