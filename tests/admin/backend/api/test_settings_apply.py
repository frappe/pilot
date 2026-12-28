from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from quart import Quart

from admin.backend.api.body import install_body_reader
from admin.backend.api.v1.settings import settings_bp
from admin.backend.api.v1.settings.config import ConfigPatcher
from pilot.config import BenchConfig
from pilot.internal.atomic_file import exclusive_file_lock


def _client(bench_root: Path, configure=None):
    bench_root.mkdir()
    config = BenchConfig.from_flat(
        bench_root.name,
        {
            "admin_domain": "admin.example.com",
            "admin_password": "secret",
        },
    )
    if configure:
        configure(config)
    (bench_root / "bench.toml").write_text(config.dumps())
    app = Quart(__name__)
    install_body_reader(app)
    app.config["BENCH_ROOT"] = bench_root
    app.register_blueprint(settings_bp, url_prefix="/api/v1/settings")
    return app.test_client()


def _worker_update() -> dict:
    return {"workers": [{"queues": ["default"], "count": 2}]}


@pytest.mark.parametrize("group", sorted(ConfigPatcher.group_types))
@pytest.mark.parametrize("value", [1, "text", True])
def test_settings_reject_a_malformed_group(tmp_path: Path, group: str, value) -> None:
    bench_root = tmp_path / "bench"
    client = _client(bench_root)
    before = (bench_root / "bench.toml").read_text()

    response = client.patch("/api/v1/settings", json={group: value})

    assert response.status_code == 422
    assert response.get_json()["error"]["code"] == "invalid_settings"
    assert (bench_root / "bench.toml").read_text() == before


def test_settings_reject_an_object_where_workers_expects_a_list(tmp_path: Path) -> None:
    client = _client(tmp_path / "bench")

    response = client.patch("/api/v1/settings", json={"workers": {"queues": ["default"]}})

    assert response.status_code == 422
    assert response.get_json()["error"]["message"] == "workers must be a list."


def test_settings_report_config_generation_failure_after_save(tmp_path: Path) -> None:
    bench_root = tmp_path / "bench"
    client = _client(bench_root)
    with patch(
        "pilot.core.bench.settings.BenchSettings.regenerate_configs",
        autospec=True,
        side_effect=RuntimeError("secret generator detail"),
    ):
        response = client.patch("/api/v1/settings", json=_worker_update())

    assert response.status_code == 500
    assert response.get_json() == {
        "error": {
            "code": "configuration_generation_failed",
            "details": {"saved": True},
            "message": "Settings were saved, but service configuration could not be regenerated.",
        }
    }
    assert b"secret generator detail" not in response.data
    assert BenchConfig.from_file(bench_root / "bench.toml").workers.groups[0].count == 2


def test_settings_report_restart_failure_without_stderr(tmp_path: Path) -> None:
    client = _client(tmp_path / "bench")
    with (
        patch("pilot.core.bench.settings.BenchSettings.regenerate_configs", autospec=True),
        patch(
            "pilot.core.bench.settings.BenchSettings.restart_running_workload",
            autospec=True,
            side_effect=RuntimeError("secret supervisor stderr"),
        ),
    ):
        response = client.patch("/api/v1/settings", json=_worker_update())

    assert response.status_code == 500
    assert response.get_json()["error"] == {
        "code": "service_restart_failed",
        "details": {"saved": True},
        "message": "Settings were saved, but running services could not be restarted.",
    }
    assert b"secret supervisor stderr" not in response.data


def test_settings_report_nginx_failure_without_exception_text(tmp_path: Path) -> None:
    def enable_production(config: BenchConfig) -> None:
        config.production.enabled = True
        config.production.process_manager = "systemd"

    # nginx is only regenerated on a production bench; production is set up out
    # of band (`pilot setup production`), not via the settings patcher.
    client = _client(tmp_path / "bench", enable_production)
    update = {
        "firewall": {
            "enabled": True,
            "default": "allow",
            "rules": [],
        },
    }
    with (
        patch("pilot.core.bench.settings.BenchSettings.regenerate_configs", autospec=True),
        patch(
            "pilot.core.bench.settings.BenchSettings.restart_running_workload",
            autospec=True,
            return_value=False,
        ),
        patch(
            "pilot.core.bench.settings.BenchSettings.regenerate_nginx",
            autospec=True,
            side_effect=RuntimeError("secret nginx detail"),
        ),
    ):
        response = client.patch("/api/v1/settings", json=update)

    assert response.status_code == 500
    assert response.get_json()["error"] == {
        "code": "nginx_apply_failed",
        "details": {"saved": True},
        "message": "Settings were saved, but nginx could not apply them.",
    }
    assert b"secret nginx detail" not in response.data


def test_settings_success_has_no_legacy_error_fields(tmp_path: Path) -> None:
    client = _client(tmp_path / "bench")
    with (
        patch("pilot.core.bench.settings.BenchSettings.regenerate_configs", autospec=True),
        patch(
            "pilot.core.bench.settings.BenchSettings.restart_running_workload",
            autospec=True,
            return_value=True,
        ),
    ):
        response = client.patch("/api/v1/settings", json=_worker_update())

    assert response.status_code == 200
    assert response.get_json() == {"restarted": True}


def test_a_port_change_on_production_rewrites_nginx_after_the_restart(tmp_path: Path) -> None:
    def enable_production(config: BenchConfig) -> None:
        config.production.enabled = True
        config.production.process_manager = "systemd"

    client = _client(tmp_path / "bench", enable_production)
    calls: list[str] = []
    with (
        patch(
            "pilot.core.bench.settings.BenchSettings.regenerate_configs",
            autospec=True,
            side_effect=lambda settings: calls.append("units"),
        ),
        patch(
            "pilot.core.bench.settings.BenchSettings.restart_running_workload",
            autospec=True,
            side_effect=lambda settings: calls.append("restart") or True,
        ),
        patch(
            "pilot.core.bench.settings.BenchSettings.regenerate_nginx",
            autospec=True,
            side_effect=lambda settings: calls.append("nginx"),
        ),
    ):
        response = client.patch("/api/v1/settings", json={"bench": {"http_port": 8123}})

    assert response.status_code == 200
    assert calls == ["units", "restart", "nginx"]


@pytest.mark.parametrize("field", ["http_port", "socketio_port"])
def test_settings_do_not_move_a_process_to_a_port_that_the_vpn_opens(tmp_path: Path, field: str) -> None:
    client = _client(tmp_path / "bench")
    (tmp_path / "common_config.toml").write_text(
        '[vpn.wireguard]\nname = "Home"\naddress = "10.8.0.12"\nprivate_key = "a"\npublic_key = "b"\n'
        'endpoint = "192.0.2.1:51820"\nallowed_networks = ["10.8.0.0/24"]\nports = [443, 18000]\n'
    )
    before = (tmp_path / "bench" / "bench.toml").read_text()
    held = []
    check = BenchConfig.check_new_ports

    def check_under_lock(config: BenchConfig, previous: set[int]) -> None:
        with pytest.raises(BlockingIOError), exclusive_file_lock(tmp_path / "vpn", blocking=False):
            pass
        held.append(True)
        check(config, previous)

    with patch.object(BenchConfig, "check_new_ports", check_under_lock):
        response = client.patch("/api/v1/settings", json={"bench": {field: 18000}})

    assert response.status_code == 422
    assert response.get_json()["error"]["message"] == "The VPN opens port 18000, so Pilot cannot use it."
    assert (tmp_path / "bench" / "bench.toml").read_text() == before
    assert held


def test_a_failed_restart_on_production_still_rewrites_nginx(tmp_path: Path) -> None:
    def enable_production(config: BenchConfig) -> None:
        config.production.enabled = True
        config.production.process_manager = "systemd"

    client = _client(tmp_path / "bench", enable_production)
    with (
        patch("pilot.core.bench.settings.BenchSettings.regenerate_configs", autospec=True),
        patch(
            "pilot.core.bench.settings.BenchSettings.restart_running_workload",
            autospec=True,
            side_effect=TimeoutError(),
        ),
        patch("pilot.core.bench.settings.BenchSettings.regenerate_nginx", autospec=True) as regenerate_nginx,
    ):
        response = client.patch("/api/v1/settings", json={"bench": {"http_port": 8123}})

    assert response.get_json()["error"]["code"] == "service_restart_failed"
    regenerate_nginx.assert_called_once()


@pytest.mark.parametrize(("timeout", "saved"), [(1500, 1500), ("1500", 1500), ("", None), (None, None)])
def test_settings_save_a_worker_timeout(tmp_path: Path, timeout, saved) -> None:
    bench_root = tmp_path / "bench"
    client = _client(bench_root)
    with (
        patch("pilot.core.bench.settings.BenchSettings.regenerate_configs", autospec=True),
        patch(
            "pilot.core.bench.settings.BenchSettings.restart_running_workload",
            autospec=True,
            return_value=True,
        ),
    ):
        response = client.patch(
            "/api/v1/settings",
            json={"workers": [{"queues": ["guard-review"], "count": 1, "timeout": timeout}]},
        )

    assert response.status_code == 200
    assert BenchConfig.from_file(bench_root / "bench.toml").workers.groups[0].timeout == saved
    assert client.get("/api/v1/settings").get_json()["workers"][0]["timeout"] == saved


@pytest.mark.parametrize("timeout", ["soon", True, 600.5, 0])
def test_settings_reject_a_bad_worker_timeout(tmp_path: Path, timeout) -> None:
    client = _client(tmp_path / "bench")

    response = client.patch(
        "/api/v1/settings", json={"workers": [{"queues": ["long"], "count": 1, "timeout": timeout}]}
    )

    assert response.status_code == 422
    assert "timeout must be a positive number of seconds" in response.get_json()["error"]["message"]


def _patch_gunicorn(client, gunicorn: dict):
    with (
        patch("pilot.core.bench.settings.BenchSettings.regenerate_configs", autospec=True) as regenerate,
        patch(
            "pilot.core.bench.settings.BenchSettings.restart_running_workload",
            autospec=True,
            return_value=True,
        ),
    ):
        return client.patch("/api/v1/settings", json={"gunicorn": gunicorn}), regenerate


def test_settings_save_the_web_workers_and_restart(tmp_path: Path) -> None:
    bench_root = tmp_path / "bench"
    client = _client(bench_root)

    response, regenerate = _patch_gunicorn(client, {"workers": "4", "threads": 6, "timeout": 300})

    assert response.get_json() == {"restarted": True}
    regenerate.assert_called_once()
    gunicorn = BenchConfig.from_file(bench_root / "bench.toml").gunicorn
    assert (gunicorn.workers, gunicorn.threads, gunicorn.timeout) == (4, 6, 300)
    assert client.get("/api/v1/settings").get_json()["gunicorn"]["workers"] == 4


def test_a_blank_web_worker_count_means_one_per_cpu(tmp_path: Path) -> None:
    def pin_workers(config: BenchConfig) -> None:
        config.gunicorn.workers = 4

    bench_root = tmp_path / "bench"
    client = _client(bench_root, pin_workers)

    response, _ = _patch_gunicorn(client, {"workers": ""})

    assert response.status_code == 200
    assert BenchConfig.from_file(bench_root / "bench.toml").gunicorn.workers is None
    settings = client.get("/api/v1/settings").get_json()["gunicorn"]
    assert settings["workers"] is None
    assert settings["default_workers"] >= 1


def test_unchanged_web_workers_do_not_restart(tmp_path: Path) -> None:
    client = _client(tmp_path / "bench")

    response, regenerate = _patch_gunicorn(client, {"threads": 8, "timeout": 120})

    assert response.get_json() == {"restarted": False}
    regenerate.assert_not_called()


@pytest.mark.parametrize(
    "gunicorn",
    [
        {"workers": 0},
        {"threads": "many"},
        {"timeout": -1},
        {"timeout": True},
        {"workers": 2.9},
        {"threads": "1e3"},
    ],
)
def test_settings_reject_invalid_web_workers(tmp_path: Path, gunicorn: dict) -> None:
    bench_root = tmp_path / "bench"
    client = _client(bench_root)
    before = (bench_root / "bench.toml").read_text()

    response, _ = _patch_gunicorn(client, gunicorn)

    assert response.status_code == 422
    assert (bench_root / "bench.toml").read_text() == before
