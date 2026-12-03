import io
import json
import urllib.error
from contextlib import contextmanager
from email.message import Message
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import psutil
import pytest

from pilot.config import BenchConfig, MariaDBConfig, RedisConfig, WorkerConfig
from pilot.config.webhook import WebhookEndpoint
from pilot.core.agent.client import AgentClient
from pilot.core.bench import Bench
from pilot.core.notification.notifier import Notifier
from pilot.core.notification.webhooks import WEBHOOK_TIMEOUT_SECONDS, WebhookDelivery, send_webhook
from pilot.core.server.monitoring import Monitor, MonitorConfigurator
from pilot.core.server.monitoring_proc import CPU_STAT_FIELDS


@pytest.fixture(autouse=True)
def _confine_monitor_logs_to_tmp_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """log_path/system_log_path/etc. are computed from cli_root() with no
    override left - pin it to tmp_path so tests never touch the real host's
    system/logs/ directory."""
    monkeypatch.setattr("pilot.core.server.Server.root", tmp_path)


def _make_bench(path: Path, name: str = "my-bench") -> Bench:
    config = BenchConfig(
        name=name,
        python_version="3.14",
        mariadb=MariaDBConfig(),
        redis=RedisConfig(),
        workers=WorkerConfig(),
    )
    return Bench(config, path)


def _make_monitor(bench: Bench) -> Monitor:
    with patch.object(MonitorConfigurator, "setup"):
        return Monitor(bench)


def _fake_proc_reads(monitor: Monitor) -> None:
    """Stub out /proc reads so tests don't depend on the host machine state."""
    reader = monitor.host.reader
    reader.load_average = lambda: (0.5, 0.4, 0.3)  # type: ignore[method-assign]
    monitor.host.cpu_percent = 12.5
    reader.memory_usage = lambda: {
        "total_bytes": 8192 * 1024**2,
        "used_bytes": 4096 * 1024**2,
        "available_bytes": 4096 * 1024**2,
        "percent": 50.0,
    }  # type: ignore[method-assign]
    reader.storage_usage = lambda: {
        "disk": {
            "total_bytes": 51200 * 1024**2,
            "used_bytes": 20480 * 1024**2,
            "free_bytes": 30720 * 1024**2,
            "percent": 40.0,
        }
    }  # type: ignore[method-assign]


def test_collect_system_metrics_writes_to_system_log_file(tmp_path: Path) -> None:
    system_log_file = tmp_path / "system-stats.log"
    monitor = _make_monitor(_make_bench(tmp_path / "my-bench"))
    _fake_proc_reads(monitor)

    with patch.object(
        type(monitor), "system_log_path", new_callable=PropertyMock, return_value=system_log_file
    ):
        monitor.collect_system_metrics()

    assert system_log_file.exists()
    entry = json.loads(system_log_file.read_text().splitlines()[-1])
    assert entry["load_avg"] == [0.5, 0.4, 0.3]
    assert entry["cpu_percent"] == 12.5
    assert entry["memory"]["percent"] == 50.0


def test_collect_system_metrics_does_not_write_app_log(tmp_path: Path) -> None:
    """System metrics must never bleed into the per-bench application log."""
    system_log_file = tmp_path / "system-stats.log"
    monitor = _make_monitor(_make_bench(tmp_path / "my-bench"))
    _fake_proc_reads(monitor)

    with patch.object(
        type(monitor), "system_log_path", new_callable=PropertyMock, return_value=system_log_file
    ):
        monitor.collect_system_metrics()

    assert not monitor.log_path.exists()


def test_collect_system_metrics_includes_storage(tmp_path: Path) -> None:
    system_log_file = tmp_path / "system-stats.log"
    monitor = _make_monitor(_make_bench(tmp_path / "my-bench"))
    _fake_proc_reads(monitor)

    with patch.object(
        type(monitor), "system_log_path", new_callable=PropertyMock, return_value=system_log_file
    ):
        monitor.collect_system_metrics()

    entry = json.loads(system_log_file.read_text().splitlines()[-1])
    assert "storage" in entry
    assert "disk" in entry["storage"]
    assert entry["storage"]["disk"]["percent"] == 40.0


def test_disk_usage_returns_expected_fields(tmp_path: Path) -> None:
    monitor = _make_monitor(_make_bench(tmp_path))
    result = monitor.host.reader.disk_usage(tmp_path)
    assert result["total_bytes"] > 0
    assert result["used_bytes"] >= 0
    assert result["free_bytes"] >= 0
    assert 0.0 <= result["percent"] <= 100.0
    assert result["total_bytes"] == result["used_bytes"] + result["free_bytes"]


def test_storage_usage_always_includes_disk(tmp_path: Path) -> None:
    monitor = _make_monitor(_make_bench(tmp_path))
    result = monitor.host.reader.storage_usage()
    assert "disk" in result
    assert result["disk"]["total_bytes"] > 0


def test_compute_cpu_breakdown_sums_to_100_percent(tmp_path: Path) -> None:
    monitor = _make_monitor(_make_bench(tmp_path))
    readings = iter(
        [
            {
                "user": 100,
                "nice": 0,
                "system": 50,
                "idle": 800,
                "iowait": 20,
                "irq": 10,
                "softirq": 10,
                "steal": 10,
            },
            {
                "user": 150,
                "nice": 0,
                "system": 70,
                "idle": 900,
                "iowait": 25,
                "irq": 12,
                "softirq": 12,
                "steal": 11,
            },
        ]
    )
    monitor.host.reader.cpu_fields = lambda: next(readings)  # type: ignore[method-assign]
    monitor.sample()
    monitor.compute()

    breakdown = monitor.host.cpu_breakdown
    assert set(breakdown) == {"user", "system", "iowait", "irq", "other", "idle"}
    assert abs(sum(breakdown.values()) - 100.0) < 0.5
    assert monitor.host.cpu_percent == round(100 - breakdown["idle"], 2)


def test_compute_cpu_breakdown_zero_delta_reports_idle(tmp_path: Path) -> None:
    """A stalled /proc/stat (identical before/after) must not divide by zero."""
    monitor = _make_monitor(_make_bench(tmp_path))
    fields = {
        "user": 100,
        "nice": 0,
        "system": 50,
        "idle": 800,
        "iowait": 20,
        "irq": 10,
        "softirq": 10,
        "steal": 10,
    }
    monitor.host.reader.cpu_fields = lambda: dict(fields)  # type: ignore[method-assign]
    monitor.sample()
    monitor.compute()

    assert monitor.host.cpu_breakdown["idle"] == 100.0
    assert monitor.host.cpu_percent == 0.0


def test_memory_usage_breakdown_sums_to_total(tmp_path: Path) -> None:
    monitor = _make_monitor(_make_bench(tmp_path))
    result = monitor.host.reader.memory_usage()

    assert set(result) >= {
        "total_bytes",
        "used_bytes",
        "cached_bytes",
        "free_bytes",
        "swap_used_bytes",
        "percent",
    }
    assert result["total_bytes"] == result["used_bytes"] + result["cached_bytes"] + result["free_bytes"]


def test_compute_io_reports_bytes_per_sec(tmp_path: Path) -> None:
    monitor = _make_monitor(_make_bench(tmp_path))
    net_readings = iter([{"rx_bytes": 1000, "tx_bytes": 200}, {"rx_bytes": 3000, "tx_bytes": 700}])
    disk_readings = iter(
        [{"read_bytes": 5000, "write_bytes": 1000}, {"read_bytes": 6000, "write_bytes": 1500}]
    )
    monitor.host.reader.net_fields = lambda: next(net_readings)  # type: ignore[method-assign]
    monitor.host.reader.disk_io_fields = lambda: next(disk_readings)  # type: ignore[method-assign]

    monitor.sample()
    monitor.compute()

    assert monitor.host.network == {"rx_bytes_per_sec": 2000.0, "tx_bytes_per_sec": 500.0}
    assert monitor.host.disk_io == {"read_bytes_per_sec": 1000.0, "write_bytes_per_sec": 500.0}


def _disk_counter(read_bytes: int, write_bytes: int) -> SimpleNamespace:
    return SimpleNamespace(read_bytes=read_bytes, write_bytes=write_bytes)


def _net_counter(bytes_recv: int, bytes_sent: int) -> SimpleNamespace:
    return SimpleNamespace(bytes_recv=bytes_recv, bytes_sent=bytes_sent)


def test_disk_io_fields_ignores_partitions(tmp_path: Path) -> None:
    """Partitions and dm-/loop devices double-count the disk underneath them."""
    monitor = _make_monitor(_make_bench(tmp_path))
    counters = {
        "sda": _disk_counter(2000, 1000),
        "sda1": _disk_counter(800, 400),
        "nvme0n1": _disk_counter(200, 100),
        "dm-0": _disk_counter(9999, 9999),
        "loop0": _disk_counter(5555, 5555),
    }
    with patch("psutil.disk_io_counters", return_value=counters):
        result = monitor.host.reader.disk_io_fields()

    assert result == {"read_bytes": 2000 + 200, "write_bytes": 1000 + 100}


def test_net_fields_excludes_loopback(tmp_path: Path) -> None:
    monitor = _make_monitor(_make_bench(tmp_path))
    counters = {
        "eth0": _net_counter(1000, 200),
        "lo": _net_counter(9999, 9999),
        "lo0": _net_counter(8888, 8888),
    }
    with patch("psutil.net_io_counters", return_value=counters):
        result = monitor.host.reader.net_fields()

    assert result == {"rx_bytes": 1000, "tx_bytes": 200}


def test_cpu_fields_defaults_absent_states_to_zero(tmp_path: Path) -> None:
    """macOS reports no iowait/irq/softirq/steal; the sample must still complete."""
    monitor = _make_monitor(_make_bench(tmp_path))
    times = SimpleNamespace(user=100.0, nice=1.0, system=50.0, idle=800.0)
    with patch("psutil.cpu_times", return_value=times):
        fields = monitor.host.reader.cpu_fields()

    assert set(fields) == set(CPU_STAT_FIELDS)
    assert fields["user"] == 100.0
    assert fields["iowait"] == 0.0
    assert fields["steal"] == 0.0


def test_proc_memory_falls_back_to_uss_without_pss(tmp_path: Path) -> None:
    """Linux reports PSS; platforms without it fall back to USS, not to zero."""
    monitor = _make_monitor(_make_bench(tmp_path))
    process = SimpleNamespace(memory_full_info=lambda: SimpleNamespace(uss=4 * 1024 * 1024))
    with patch("psutil.Process", return_value=process):
        assert monitor._proc_memory_bytes(1234) == 4 * 1024 * 1024

    process = SimpleNamespace(
        memory_full_info=lambda: SimpleNamespace(pss=2 * 1024 * 1024, uss=4 * 1024 * 1024)
    )
    with patch("psutil.Process", return_value=process):
        assert monitor._proc_memory_bytes(1234) == 2 * 1024 * 1024


def test_io_bytes_is_zero_where_the_platform_has_no_counters(tmp_path: Path) -> None:
    monitor = _make_monitor(_make_bench(tmp_path))
    with patch("psutil.Process", return_value=SimpleNamespace()):
        assert monitor._io_bytes(1234) == (0, 0)

    process = SimpleNamespace(io_counters=lambda: SimpleNamespace(read_bytes=500, write_bytes=250))
    with patch("psutil.Process", return_value=process):
        assert monitor._io_bytes(1234) == (500, 250)


def test_collect_application_metrics_marks_a_vanished_process_missing(tmp_path: Path) -> None:
    """A pid that exits between resolution and reading must not kill the tick."""
    monitor = _make_monitor(_make_bench(tmp_path / "my-bench"))
    monitor._targets = {"web": 4242}
    app_log = tmp_path / "app.log"

    with (
        patch.object(type(monitor), "log_path", new_callable=PropertyMock, return_value=app_log),
        patch("psutil.Process", side_effect=psutil.NoSuchProcess(4242)),
    ):
        monitor.collect_application_metrics()

    entry = json.loads(app_log.read_text().splitlines()[-1])
    assert entry["processes"] == [{"service": "web", "pid": 4242, "missing": True}]


DATABASE_VM_RECORD = {"time": "2026-11-24T10:00:00+00:00", "memory": {"total_bytes": 16 * 1024**3}}


def _database_monitor(tmp_path: Path, remote: bool) -> Monitor:
    monitor = _make_monitor(_make_bench(tmp_path / "my-bench"))
    if remote:
        monitor.bench.config.mariadb = MariaDBConfig(remote=True, host="fdaa:1:2::9", agent_token="token")
    monitor.db_log_path.parent.mkdir(parents=True, exist_ok=True)
    return monitor


@contextmanager
def _mariadb_status():
    from pilot.core.database.engines import MariaDB

    database = MagicMock(spec=MariaDB)
    database.get_global_status.return_value = {"Questions": "5"}
    database.get_global_variables.return_value = {"innodb_buffer_pool_size": "1024"}
    with patch("pilot.core.database.make_database", return_value=database):
        yield


def _collect_database_tick(monitor: Monitor) -> None:
    monitor.collect_database_metrics(monitor.collect_database_server_metrics())


def _last_record(path: Path) -> dict:
    return json.loads(path.read_text().splitlines()[-1])


def test_a_remote_server_logs_its_vm_and_records_the_vm_memory(tmp_path: Path) -> None:
    monitor = _database_monitor(tmp_path, remote=True)

    with (
        patch.object(AgentClient, "request", return_value=DATABASE_VM_RECORD) as request,
        _mariadb_status(),
    ):
        _collect_database_tick(monitor)

    request.assert_called_once_with("GET", "/metrics", timeout=AgentClient.metrics_timeout)
    assert _last_record(monitor.database_server_log_path) == DATABASE_VM_RECORD
    assert _last_record(monitor.db_log_path)["total_ram_bytes"] == 16 * 1024**3


def test_a_local_server_asks_no_agent_and_records_this_host_memory(tmp_path: Path) -> None:
    monitor = _database_monitor(tmp_path, remote=False)

    with patch.object(AgentClient, "request") as request, _mariadb_status():
        _collect_database_tick(monitor)

    request.assert_not_called()
    assert not monitor.database_server_log_path.exists()
    assert _last_record(monitor.db_log_path)["total_ram_bytes"] == psutil.virtual_memory().total


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("timed out"),
        # An older Pilot on the database VM does not know the request.
        urllib.error.HTTPError("http://agent/metrics", 404, "Not Found", Message(), io.BytesIO()),
    ],
)
def test_an_unreachable_or_older_agent_is_skipped(tmp_path: Path, error: Exception) -> None:
    monitor = _database_monitor(tmp_path, remote=True)

    with patch("urllib.request.urlopen", side_effect=error), _mariadb_status():
        _collect_database_tick(monitor)

    assert not monitor.database_server_log_path.exists()
    # The app VM's memory would make the buffer pool share wrong, so the tick records none.
    assert _last_record(monitor.db_log_path)["total_ram_bytes"] is None


def test_slow_queries_are_collected_from_the_log_size_of_the_previous_tick(tmp_path: Path) -> None:
    """Each tick has a new monitor and engine, so the size lives with the collected queries."""
    from pilot.core.database.engines import MariaDB

    monitor = _database_monitor(tmp_path, remote=True)
    database = MagicMock(spec=MariaDB)
    database.is_slow_log_enabled.return_value = True
    database.get_new_slow_queries.side_effect = [([], 4096), ([], 4096)]

    with patch("pilot.core.database.make_database", return_value=database):
        monitor.collect_slow_queries()
        monitor.collect_slow_queries()

    assert [call.args for call in database.get_new_slow_queries.call_args_list] == [(None, 0), (None, 4096)]


def _alerting_monitor(tmp_path: Path, **limits: int) -> Monitor:
    bench = _make_bench(tmp_path / "my-bench")
    for name, value in {
        "cpu_usage_limit": 0,
        "memory_usage_limit": 0,
        "disk_space_limit": 0,
        **limits,
    }.items():
        setattr(bench.config.resource_limits, name, value)
    monitor = _make_monitor(bench)
    # MonitorConfigurator.setup() makes this directory on a real host, and it
    # is patched out here.
    monitor.alerts_path.parent.mkdir(parents=True, exist_ok=True)
    bench.config.webhook_endpoints = [WebhookEndpoint("https://alerts.example.com", "tok")]
    return monitor


@contextmanager
def _captured_alerts():
    """Collect what reaches the webhook sink. Central is not enrolled on a bare
    test config, so Notifier.send() falls through to the webhooks alone."""
    payloads: list[dict] = []

    def capture(endpoint, body):
        payloads.append(body)
        return WebhookDelivery(200, "")

    with patch("pilot.core.notification.webhooks.send_webhook", capture):
        yield payloads


def _breached(payloads: list[dict]) -> list[list[str]]:
    return [[item["limit"] for item in payload["context"]["breached_limits"]] for payload in payloads]


def _system_record(cpu: float = 10.0, memory: float = 10.0, disk: float = 10.0) -> dict:
    return {
        "time": "2026-08-10T12:00:00+00:00",
        "cpu_percent": cpu,
        "memory": {"percent": memory},
        "storage": {"disk": {"percent": disk}},
    }


def test_alert_waits_for_the_breach_to_be_sustained(tmp_path: Path) -> None:
    monitor = _alerting_monitor(tmp_path, cpu_usage_limit=80)

    with _captured_alerts() as payloads:
        monitor.send_alert_if_required(_system_record(cpu=95.0))

    assert payloads == []
    assert list(json.loads(monitor.alerts_path.read_text())) == ["cpu_usage_limit"]


def test_alert_fires_once_the_breach_outlives_the_window(tmp_path: Path) -> None:
    monitor = _alerting_monitor(tmp_path, cpu_usage_limit=80)
    monitor.send_alert_if_required(_system_record(cpu=95.0))
    _age_alerts(monitor)

    with _captured_alerts() as payloads:
        monitor.send_alert_if_required(_system_record(cpu=95.0))
        monitor.send_alert_if_required(_system_record(cpu=95.0))

    assert _breached(payloads) == [["cpu_usage_limit"]], "a sustained breach alerts once, not every tick"


def test_alert_covers_only_the_limits_the_operator_set(tmp_path: Path) -> None:
    """Memory is over 90% here but has no configured limit, so it is not an alert."""
    monitor = _alerting_monitor(tmp_path, cpu_usage_limit=80)
    monitor.send_alert_if_required(_system_record(cpu=95.0, memory=99.0))
    _age_alerts(monitor)

    with _captured_alerts() as payloads:
        monitor.send_alert_if_required(_system_record(cpu=95.0, memory=99.0))

    assert _breached(payloads) == [["cpu_usage_limit"]]


def test_recovering_below_the_threshold_clears_the_alerts_file(tmp_path: Path) -> None:
    monitor = _alerting_monitor(tmp_path, cpu_usage_limit=80, disk_space_limit=90)

    with _captured_alerts():
        monitor.send_alert_if_required(_system_record(cpu=95.0, disk=95.0))
        monitor.send_alert_if_required(_system_record(cpu=95.0, disk=10.0))

        assert list(json.loads(monitor.alerts_path.read_text())) == ["cpu_usage_limit"]

        monitor.send_alert_if_required(_system_record(cpu=10.0, disk=10.0))

    assert not monitor.alerts_path.exists(), "nothing breaching means no file to keep"


def test_a_recovered_limit_starts_its_window_over(tmp_path: Path) -> None:
    monitor = _alerting_monitor(tmp_path, cpu_usage_limit=80)
    monitor.send_alert_if_required(_system_record(cpu=95.0))
    _age_alerts(monitor)
    monitor.send_alert_if_required(_system_record(cpu=10.0))

    with _captured_alerts() as payloads:
        monitor.send_alert_if_required(_system_record(cpu=95.0))

    assert payloads == [], "the second breach has to sustain on its own before alerting"


def test_usage_back_under_the_limit_after_an_alert_sends_a_recovery(tmp_path: Path) -> None:
    monitor = _alerting_monitor(tmp_path, cpu_usage_limit=80)
    monitor.send_alert_if_required(_system_record(cpu=95.0))
    _age_alerts(monitor)

    with _captured_alerts() as payloads:
        monitor.send_alert_if_required(_system_record(cpu=95.0))
        monitor.send_alert_if_required(_system_record(cpu=10.0))
        assert len(payloads) == 1, "usage must stay under the limit for the window to resolve"
        _age_alerts(monitor)
        monitor.send_alert_if_required(_system_record(cpu=10.0))

    assert [payload["event"] for payload in payloads] == [
        "resource_limit_breached",
        "resource_limit_recovered",
    ]
    assert payloads[1]["context"]["recovered_limits"] == ["cpu_usage_limit"]
    assert payloads[1]["severity"] == "Info"


def test_a_retried_alert_repeats_the_readings_it_fired_on(tmp_path: Path) -> None:
    monitor = _alerting_monitor(tmp_path, cpu_usage_limit=80)
    monitor.send_alert_if_required(_system_record(cpu=95.0))
    _age_alerts(monitor)

    def refuse(endpoint, body):
        raise urllib.error.URLError("connection refused")

    with patch("pilot.core.notification.webhooks.send_webhook", refuse):
        monitor.send_alert_if_required(_system_record(cpu=95.0))
    with _captured_alerts() as payloads:
        monitor.send_alert_if_required(_system_record(cpu=10.0))

    assert payloads[0]["message"] == "my-bench: cpu_usage_limit at 95.0%"


def test_a_limit_turned_off_during_an_alert_sends_no_recovery(tmp_path: Path) -> None:
    monitor = _alerting_monitor(tmp_path, cpu_usage_limit=80)
    monitor.send_alert_if_required(_system_record(cpu=95.0))
    _age_alerts(monitor)
    with _captured_alerts():
        monitor.send_alert_if_required(_system_record(cpu=95.0))
    monitor.bench.config.resource_limits.cpu_usage_limit = 0

    with _captured_alerts() as payloads:
        monitor.send_alert_if_required(_system_record(cpu=95.0))

    assert payloads == []


def test_a_corrupt_alerts_file_is_logged_and_does_not_stop_the_tick(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    monitor = _alerting_monitor(tmp_path, cpu_usage_limit=80)
    monitor.alerts_path.write_text("not json")

    with _captured_alerts():
        monitor.send_alert_if_required(_system_record(cpu=95.0))

    assert "is damaged" in caplog.text

    assert list(json.loads(monitor.alerts_path.read_text())) == ["cpu_usage_limit"]


def _age_alerts(monitor: Monitor) -> None:
    """Push every alert past its window, whether it waits to fire or to resolve."""
    state = json.loads(monitor.alerts_path.read_text())
    for entry in state.values():
        for field in ("since", "clear_since"):
            if field in entry:
                entry[field] -= monitor.alert_window_seconds + 1
    monitor.alerts_path.write_text(json.dumps(state))


def test_alert_body_matches_centrals_event_schema(tmp_path: Path) -> None:
    """Central gets event, message and context; the feed and webhooks also use the title,
    category, severity and dashboard route."""
    bench = _make_bench(tmp_path / "my-bench")
    bench.config.resource_limits.cpu_usage_limit = 80
    monitor = _make_monitor(bench)

    payload = monitor._alert_payload(list(monitor.get_breaches(_system_record(cpu=95.0)).values()))

    assert set(payload) == {"event", "title", "category", "severity", "action_route", "message", "context"}
    assert payload["event"] == "resource_limit_breached"
    assert (payload["title"], payload["category"], payload["severity"]) == (
        "Resource limit breached",
        "Server",
        "Warning",
    )
    assert payload["message"] == "my-bench: cpu_usage_limit at 95.0%"
    assert payload["context"]["breached_limits"] == [
        {"limit": "cpu_usage_limit", "threshold": 80, "reading": 95.0}
    ]
    assert payload["context"]["bench"] == "my-bench"
    json.dumps(payload)


def test_send_webhook_posts_github_style_json_with_a_signature() -> None:
    import hashlib
    import hmac

    captured = {}

    class Response:
        status = 202

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, size=-1):
            return b"accepted"

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        captured["timeout"] = timeout
        return Response()

    body = {"event": "site_down", "delivery": "abc", "context": {}}
    with patch("urllib.request.urlopen", fake_urlopen):
        delivery = send_webhook(WebhookEndpoint("https://alerts.example.com/pilot", "tok-123"), body)

    request = captured["request"]
    signature = hmac.new(b"tok-123", request.data, hashlib.sha256).hexdigest()
    assert delivery == WebhookDelivery(202, "accepted")
    assert request.get_method() == "POST", "urllib sends the verb verbatim, so it has to be upper case"
    assert json.loads(request.data) == body
    assert request.get_header("Authorization") == "Bearer tok-123"
    assert request.get_header("X-pilot-signature-256") == f"sha256={signature}"
    assert request.get_header("X-pilot-event") == "site_down"
    assert request.get_header("X-pilot-delivery") == "abc"
    assert captured["timeout"] == WEBHOOK_TIMEOUT_SECONDS


def test_send_webhook_without_a_token_sends_no_auth() -> None:
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["request"] = request
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)

    with patch("urllib.request.urlopen", fake_urlopen):
        delivery = send_webhook(
            WebhookEndpoint("https://alerts.example.com"), {"event": "x", "delivery": "d"}
        )

    assert captured["request"].get_header("Authorization") is None
    assert delivery.status == 404 and not delivery.is_success


def test_alert_reaches_every_webhook_even_when_one_is_down(tmp_path: Path) -> None:
    bench = _make_bench(tmp_path / "my-bench")
    bench.config.resource_limits.cpu_usage_limit = 80
    bench.config.webhook_endpoints = [
        WebhookEndpoint("https://down.example.com", "tok-a"),
        WebhookEndpoint("https://up.example.com", "tok-b"),
    ]
    reached = []

    def fake_send(endpoint, body):
        if endpoint.url == "https://down.example.com":
            raise urllib.error.URLError("connection refused")
        reached.append(endpoint.url)
        return WebhookDelivery(200, "")

    with patch("pilot.core.notification.webhooks.send_webhook", fake_send):
        delivered = Notifier(bench).send({"event": "x", "message": "m", "context": {}})

    assert reached == ["https://up.example.com"]
    assert delivered is True, "one sink answering is a delivered alert"


def test_an_alert_no_sink_accepted_is_not_delivered(tmp_path: Path) -> None:
    """The caller marks the condition notified off this, so a round where
    everything was down must not count."""
    bench = _make_bench(tmp_path / "my-bench")
    bench.config.webhook_endpoints = [WebhookEndpoint("https://down.example.com", "tok")]

    def refuse(endpoint, body):
        raise urllib.error.URLError("connection refused")

    with patch("pilot.core.notification.webhooks.send_webhook", refuse):
        delivered = Notifier(bench).send({"event": "x", "message": "m", "context": {}})

    assert delivered is False


def test_an_undelivered_alert_is_recorded_locally_once(tmp_path: Path) -> None:
    """A due condition stays due until a sink accepts it, so the delivery attempt
    repeats every tick. The bench's own feed must not grow a row per tick with it."""
    monitor = _alerting_monitor(tmp_path, cpu_usage_limit=80)

    def refuse(endpoint, body):
        raise urllib.error.URLError("connection refused")

    with patch("pilot.core.notification.webhooks.send_webhook", refuse):
        monitor.send_alert_if_required(_system_record(cpu=95.0))
        _age_alerts(monitor)
        for _ in range(5):
            monitor.send_alert_if_required(_system_record(cpu=95.0))

    recorded = monitor.bench.notifications.list(10)
    assert [item.title for item in recorded] == ["Resource limit breached"]


def test_a_breach_that_recovers_and_returns_is_recorded_again(tmp_path: Path) -> None:
    """A resolved limit that breaks a second time is a new incident and earns new rows."""
    monitor = _alerting_monitor(tmp_path, cpu_usage_limit=80)

    with _captured_alerts():
        monitor.send_alert_if_required(_system_record(cpu=95.0))
        _age_alerts(monitor)
        monitor.send_alert_if_required(_system_record(cpu=95.0))

        monitor.send_alert_if_required(_system_record(cpu=10.0))
        _age_alerts(monitor)
        monitor.send_alert_if_required(_system_record(cpu=10.0))

        monitor.send_alert_if_required(_system_record(cpu=95.0))
        _age_alerts(monitor)
        monitor.send_alert_if_required(_system_record(cpu=95.0))

    assert [item.title for item in monitor.bench.notifications.list(10)] == [
        "Resource limit breached",
        "Resource use back under the limit",
        "Resource limit breached",
    ]


def test_a_local_record_that_failed_is_retried_on_the_next_tick(tmp_path: Path) -> None:
    """Recording once per breach must not mean losing the breach when the write
    itself fails - the condition stays unrecorded so the next tick tries again."""
    from pilot.core.notification import NotificationStore

    monitor = _alerting_monitor(tmp_path, cpu_usage_limit=80)

    def refuse(endpoint, body):
        raise urllib.error.URLError("connection refused")

    with patch("pilot.core.notification.webhooks.send_webhook", refuse):
        monitor.send_alert_if_required(_system_record(cpu=95.0))
        _age_alerts(monitor)

        with patch.object(NotificationStore, "create", side_effect=OSError("no space left on device")):
            monitor.send_alert_if_required(_system_record(cpu=95.0))

        assert monitor.bench.notifications.list(10) == [], "the failed write left nothing behind"

        monitor.send_alert_if_required(_system_record(cpu=95.0))

    assert [item.title for item in monitor.bench.notifications.list(10)] == ["Resource limit breached"]


def test_a_delivered_alert_whose_local_write_failed_is_still_recorded(tmp_path: Path) -> None:
    """Delivery and the bench's own record are tracked apart, so a failed write is still retried."""
    from pilot.core.notification import NotificationStore

    monitor = _alerting_monitor(tmp_path, cpu_usage_limit=80)

    with _captured_alerts():
        monitor.send_alert_if_required(_system_record(cpu=95.0))
        _age_alerts(monitor)

        with patch.object(NotificationStore, "create", side_effect=OSError("no space left on device")):
            monitor.send_alert_if_required(_system_record(cpu=95.0))

        assert monitor.bench.notifications.list(10) == []
        assert json.loads(monitor.alerts_path.read_text())["cpu_usage_limit"]["sent"] is True

        monitor.send_alert_if_required(_system_record(cpu=95.0))

    assert [item.title for item in monitor.bench.notifications.list(10)] == ["Resource limit breached"]


def test_run_every_keeps_running_after_a_failed_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    from pilot.core.server import monitoring

    ticks: list[str] = []

    def job() -> None:
        ticks.append("tick")
        if len(ticks) == 1:
            raise RuntimeError("one bad tick")
        raise KeyboardInterrupt

    monkeypatch.setattr(monitoring.time, "sleep", lambda seconds: None)
    with pytest.raises(KeyboardInterrupt):
        monitoring.run_every(10.0, job)

    assert ticks == ["tick", "tick"]


def test_main_pings_sites_on_their_own_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    from pilot.core.server import monitoring
    from pilot.core.site import uptime_monitoring

    loops: list[tuple[str, float, object]] = []
    started = {name: threading.Event() for name in ("uptime", "rollups", "telemetry")}

    def record_loop(interval: float, job: object) -> None:
        loops.append((threading.current_thread().name, interval, job))
        if threading.current_thread().name in started:
            started[threading.current_thread().name].set()

    monkeypatch.setattr(monitoring, "run_every", record_loop)

    monitoring.main()

    assert all(event.wait(timeout=5) for event in started.values())
    *loops, (name, interval, uptime) = sorted(loops, key=lambda loop: loop[0])
    assert (name, interval) == ("uptime", monitoring.UPTIME_INTERVAL)
    assert loops == [
        ("MainThread", monitoring.METRICS_INTERVAL, monitoring.collect_metrics),
        ("rollups", monitoring.ROLLUP_INTERVAL, monitoring.update_site_rollups),
        ("telemetry", monitoring.TELEMETRY_INTERVAL, monitoring.send_telemetry),
    ]
    assert isinstance(uptime.__self__, uptime_monitoring.UptimeRunner)


def test_site_rollups_update_every_bench_and_survive_one_failure(tmp_path) -> None:
    from pilot.core.server import monitoring

    benches = [(tmp_path / "a", object()), (tmp_path / "b", object())]
    updated = []

    def update(self) -> None:
        updated.append((type(self).__name__, self.bench_path))
        if self.bench_path == tmp_path / "a":
            raise OSError("log unreadable")

    with (
        patch("pilot.core.bench.directory.BenchDirectory.iter_configs", return_value=benches),
        patch("pilot.core.bench.Bench", side_effect=lambda config, path: SimpleNamespace(path=path)),
        patch.object(monitoring.UptimeRollup, "__init__", _remember_bench),
        patch.object(monitoring.UptimeRollup, "update", update),
        patch.object(monitoring.SiteActivityRollup, "__init__", _remember_bench),
        patch.object(monitoring.SiteActivityRollup, "update", update),
    ):
        monitoring.update_site_rollups()

    assert updated == [
        ("UptimeRollup", tmp_path / "a"),
        ("SiteActivityRollup", tmp_path / "a"),
        ("UptimeRollup", tmp_path / "b"),
        ("SiteActivityRollup", tmp_path / "b"),
    ]


def _remember_bench(self, bench) -> None:
    self.bench_path = bench.path
