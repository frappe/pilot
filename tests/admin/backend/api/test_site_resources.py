from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from pilot.exceptions import DomainConflictError, DomainProviderError, DomainProviderUnavailableError
from tests.admin.backend.test_admin_app import _client


def _write_site(bench_root: Path, name: str) -> None:
    site_path = bench_root / "sites" / name
    site_path.mkdir(parents=True)
    (site_path / "site_config.json").write_text(json.dumps({"installed_apps": []}))


def test_delete_site_returns_accepted_task_resource(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    _write_site(bench_root, "s.localhost")

    with patch(
        "pilot.internal.tasks.runner.task_workers.wake",
        return_value=False,
    ):
        response = client.delete("/api/v1/sites/s.localhost")

    body = response.get_json()
    assert response.status_code == 202
    assert response.headers["Location"] == f"/api/v1/tasks/{body['task_id']}"
    assert body["command"] == "drop-site"
    assert body["args"] == {"site": "s.localhost", "no_backup": False}


def test_delete_site_can_skip_the_backup(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    _write_site(bench_root, "s.localhost")

    with patch("pilot.internal.tasks.runner.task_workers.wake", return_value=False):
        response = client.delete("/api/v1/sites/s.localhost?no_backup=1")

    assert response.status_code == 202
    assert response.get_json()["args"] == {"site": "s.localhost", "no_backup": True}


def test_delete_site_returns_not_found_without_starting_task(tmp_path: Path) -> None:
    client = _client(tmp_path / "benches" / "current")

    with patch("admin.backend.api.v1.sites.core.DropSiteTask.queue") as queue:
        response = client.delete("/api/v1/sites/missing.localhost")

    assert response.status_code == 404
    queue.assert_not_called()


def test_delete_site_rejects_symlink_without_starting_task(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    outside = tmp_path / "outside"
    _write_site(outside, "linked.localhost")
    sites = bench_root / "sites"
    sites.mkdir()
    (sites / "linked.localhost").symlink_to(outside / "sites" / "linked.localhost", target_is_directory=True)

    with patch("admin.backend.api.v1.sites.core.DropSiteTask.queue") as queue:
        response = client.delete("/api/v1/sites/linked.localhost")

    assert response.status_code == 404
    queue.assert_not_called()


def test_same_site_mutations_cannot_queue_together(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)

    with (
        patch("admin.backend.api.v1.sites.core.new_site_name_error", return_value=None),
        patch(
            "pilot.internal.tasks.runner.task_workers.wake",
            return_value=False,
        ),
    ):
        first = client.post("/api/v1/sites", json={"name": "s.localhost"})
        conflict = client.post("/api/v1/sites", json={"name": "s.localhost"})

    assert first.status_code == 202
    assert conflict.status_code == 409
    assert conflict.get_json()["error"]["code"] == "task_conflict"


def test_invalid_idempotency_key_is_a_validation_error(tmp_path: Path) -> None:
    client = _client(tmp_path / "benches" / "current")

    with patch("admin.backend.api.v1.sites.core.new_site_name_error", return_value=None):
        response = client.post(
            "/api/v1/sites",
            json={"name": "s.localhost"},
            headers={"Idempotency-Key": "x" * 256},
        )

    assert response.status_code == 422
    assert response.get_json()["error"]["code"] == "invalid_task"


def test_site_creation_rejects_symlinked_sites_root(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    outside = tmp_path / "outside-sites"
    outside.mkdir()
    (bench_root / "sites").symlink_to(outside, target_is_directory=True)

    with patch("admin.backend.api.v1.sites.core.NewSiteTask.queue") as queue:
        create = client.post(
            "/api/v1/sites",
            json={"name": "s.localhost"},
        )

    assert create.status_code == 422
    queue.assert_not_called()


def test_site_creation_refuses_a_name_the_provider_holds(tmp_path: Path) -> None:
    client = _client(tmp_path / "benches" / "current")

    with (
        patch(
            "pilot.core.adapters.domain_provider.DomainRouteProvider.check_new_site_name",
            side_effect=DomainConflictError("The domain shop.example.com is already registered."),
        ),
        patch("admin.backend.api.v1.sites.core.NewSiteTask.queue") as queue,
    ):
        response = client.post("/api/v1/sites", json={"name": "shop.example.com"})

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "site_name_conflict"
    queue.assert_not_called()


@pytest.mark.parametrize("error_type", [DomainProviderError, DomainProviderUnavailableError])
def test_site_creation_shows_why_the_provider_refuses_a_name(
    tmp_path: Path, error_type: type[DomainProviderError]
) -> None:
    client = _client(tmp_path / "benches" / "current")
    reason = "The domain proxy.example.com is reserved. Choose another name."

    with (
        patch(
            "pilot.core.adapters.domain_provider.DomainRouteProvider.check_new_site_name",
            side_effect=error_type(reason),
        ),
        patch("admin.backend.api.v1.sites.core.NewSiteTask.queue") as queue,
    ):
        response = client.post("/api/v1/sites", json={"name": "proxy.example.com"})

    assert response.status_code == 422
    assert response.get_json()["error"]["message"] == reason
    queue.assert_not_called()


def test_list_sites_labels_each_site_by_its_primary_domain(tmp_path: Path) -> None:
    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    _write_site(bench_root, "plain.localhost")
    _write_site(bench_root, "custom.localhost")
    config = {"installed_apps": [], "domains": ["erp.example.com"], "host_name": "https://erp.example.com"}
    (bench_root / "sites" / "custom.localhost" / "site_config.json").write_text(json.dumps(config))

    response = client.get("/api/v1/sites")

    labels = {site["name"]: site["primary_domain"] for site in response.get_json()}
    assert response.status_code == 200
    assert labels == {"plain.localhost": "plain.localhost", "custom.localhost": "erp.example.com"}


def test_list_sites_includes_uptime_and_requests_from_the_hourly_rollups(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    bench_root = tmp_path / "benches" / "current"
    client = _client(bench_root)
    _write_site(bench_root, "s.localhost")
    now = datetime.now(UTC)
    logs = bench_root / "logs"
    logs.mkdir(exist_ok=True)
    uptime = [
        {"time": (now - timedelta(minutes=minutes)).isoformat(), "site": "s.localhost", "up": up}
        for minutes, up in [(30, True), (20, False), (10, True), (5, True)]
    ]
    (logs / "uptime.json.log").write_text("\n".join(json.dumps(record) for record in uptime) + "\n")
    requests = [
        {
            "timestamp": (now - timedelta(minutes=5)).isoformat(),
            "site": "s.localhost",
            "transaction_type": "request",
            "duration": 1,
            "request": {"path": "/app"},
        },
        {
            "timestamp": (now - timedelta(minutes=4)).isoformat(),
            "site": "s.localhost",
            "transaction_type": "request",
            "duration": 1,
            "request": {"path": "/api/method/ping"},
        },
        {
            "timestamp": (now - timedelta(minutes=3)).isoformat(),
            "site": "s.localhost",
            "transaction_type": "job",
            "duration": 1,
        },
    ]
    (logs / "monitor.json.log").write_text("\n".join(json.dumps(record) for record in requests) + "\n")
    assert client.get("/api/v1/sites").get_json()[0]["uptime_percent"] is None

    from pilot.core.bench import Bench
    from pilot.core.site.activity_rollup import SiteActivityRollup
    from pilot.core.site.hourly_rollup import UptimeRollup

    UptimeRollup(Bench(bench_root)).update()
    SiteActivityRollup(Bench(bench_root)).update()
    site = client.get("/api/v1/sites").get_json()[0]

    assert site["uptime_percent"] == 75.0
    assert sum(site["requests"]) == 1
    assert len(site["requests"]) == 24
    assert site["ssl"] is False
