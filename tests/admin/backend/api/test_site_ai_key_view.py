from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from pilot.integrations.central.client import CentralClient, CentralClientError
from tests.admin.backend.test_admin_app import _client

URL = "/api/v1/sites/site.local/ai-key"
KEY = {"gateway_url": "https://ai.example.test", "api_key": "secret-key", "cap": 25}


@pytest.fixture
def bench_root(tmp_path: Path) -> Path:
    return tmp_path / "benches" / "current"


@pytest.fixture
def bundled_credits():
    """The plan of the server comes with 25 US dollars of AI usage a month."""
    with patch.object(CentralClient, "get_bundled_ai_credits", return_value=25) as credits:
        yield credits


@pytest.fixture
def client(tmp_path: Path, bench_root: Path, bundled_credits):
    """A signed-in client of a bench that Central manages."""
    from pilot.config.common import CommonConfig

    client = _client(bench_root)
    (bench_root / "sites").mkdir(parents=True, exist_ok=True)
    with CommonConfig.open(tmp_path / "benches") as common:
        common.central.enabled = True
        common.central.bootstrapped = True
    return client


def _common_site_config(bench_root: Path) -> dict:
    return json.loads((bench_root / "sites" / "common_site_config.json").read_text())


def test_a_created_key_goes_to_every_site_and_not_to_the_caller(client, bench_root: Path) -> None:
    (bench_root / "sites" / "common_site_config.json").write_text(json.dumps({"db_host": "127.0.0.1"}))

    with patch.object(CentralClient, "create_ai_key", return_value=KEY) as mint:
        response = client.post(URL)

    assert (response.status_code, response.get_json()) == (200, {"cap": 25})
    # The cap is the AI credits that Central reports for the server's plan.
    mint.assert_called_once_with(25)
    assert _common_site_config(bench_root) == {
        "db_host": "127.0.0.1",
        "ai_keys": [{"gateway_url": "https://ai.example.test", "api_key": "secret-key"}],
    }


def test_a_damaged_site_config_stops_the_mint(client, bench_root: Path) -> None:
    (bench_root / "sites" / "common_site_config.json").write_text("{")

    with patch.object(CentralClient, "create_ai_key", return_value=KEY) as mint:
        response = client.post(URL)

    assert response.status_code == 503
    mint.assert_not_called()


def test_a_plan_without_ai_credits_mints_no_key(client, bench_root: Path, bundled_credits) -> None:
    bundled_credits.return_value = 0

    with patch.object(CentralClient, "create_ai_key", return_value=KEY) as mint:
        response = client.post(URL)

    assert response.status_code == 422
    assert response.get_json()["error"]["code"] == "no_ai_credits"
    mint.assert_not_called()
    assert not (bench_root / "sites" / "common_site_config.json").exists()


def test_a_refusal_from_central_keeps_its_status_and_reason(client, bench_root: Path) -> None:
    refusal = CentralClientError("This server can't take an AI key now.", status_code=417)

    with patch.object(CentralClient, "create_ai_key", side_effect=refusal):
        response = client.post(URL)

    assert response.status_code == 417
    assert response.get_json()["error"]["message"] == "This server can't take an AI key now."
    assert not (bench_root / "sites" / "common_site_config.json").exists()


def test_the_cap_goes_to_central(client) -> None:
    with patch.object(CentralClient, "set_ai_credit_cap", return_value={"cap": 40}) as set_cap:
        response = client.patch(URL, json={"cap": 40})

    assert (response.status_code, response.get_json()) == (200, {"cap": 40})
    set_cap.assert_called_once_with(40)


def test_an_unreachable_central_is_a_502(client) -> None:
    with patch.object(CentralClient, "set_ai_credit_cap", side_effect=CentralClientError("down")):
        response = client.patch(URL, json={"cap": 40})

    assert response.status_code == 502
    assert response.get_json()["error"]["code"] == "central_unreachable"


def test_a_server_without_central_has_no_ai_key(tmp_path: Path) -> None:
    client = _client(tmp_path / "benches" / "current")

    assert client.post(URL).status_code == 503
    assert client.patch(URL, json={"cap": 40}).status_code == 503


def test_the_central_calls_name_the_billing_methods() -> None:
    with patch.object(CentralClient, "forward", return_value=KEY | {"credits": 25}) as forward:
        assert CentralClient().get_bundled_ai_credits() == 25
        CentralClient().create_ai_key(25)
        CentralClient().set_ai_credit_cap(40)

    credits, create, set_cap = forward.call_args_list
    assert credits.args == ("central.billing.api.billing_api.get_bundled_ai_credits", "GET")
    assert create.args == ("central.billing.api.billing_api.create_ai_key", "POST", {"cap": 25})
    assert create.kwargs == {"timeout": CentralClient.AI_KEY_TIMEOUT_SECONDS}
    assert set_cap.args == ("central.billing.api.billing_api.set_ai_credit_cap", "POST", {"cap": 40})
