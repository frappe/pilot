"""Light-weight monitoring daemon for bench process and system metrics."""

from __future__ import annotations

import json
import threading
import time
import traceback
import typing
from datetime import UTC, datetime
from pathlib import Path

import psutil

from pilot.config.alert_limit import RESOURCE_LIMIT_FIELDS
from pilot.core.bench.telemetry import DatumCredential
from pilot.core.notification.alert_log import FIRING, RESOLVED, AlertLog
from pilot.core.server import Server
from pilot.core.server.monitoring_config import MonitorConfigurator
from pilot.core.server.monitoring_datum import SEND_INTERVAL, TelemetryShipper
from pilot.core.server.monitoring_proc import ProcMetricsReader
from pilot.core.server.monitoring_processes import ProcessResolver
from pilot.core.site import uptime_monitoring
from pilot.core.site.activity_rollup import SiteActivityRollup
from pilot.core.site.hourly_rollup import UptimeRollup
from pilot.internal.jsonl_log import utc_now

if typing.TYPE_CHECKING:
    from pilot.core.bench import Bench

# Gap between the two samples used to turn cumulative counters into a rate.
CPU_SAMPLE_INTERVAL = 1.0
# Seconds from the end of one tick to the start of the next.
METRICS_INTERVAL = 10.0
UPTIME_INTERVAL = 15.0
ROLLUP_INTERVAL = 60.0
TELEMETRY_INTERVAL = SEND_INTERVAL.total_seconds()

ALERT_EVENT = "resource_limit_breached"



class Monitor:
    # Raw MariaDB status counters/gauges + variables logged per cycle; the provider
    # turns consecutive samples into rates.
    db_status_keys = (
        "Com_insert",
        "Com_update",
        "Com_delete",
        "Com_select",
        "Questions",
        "Innodb_buffer_pool_reads",
        "Innodb_buffer_pool_read_requests",
        "Innodb_row_lock_time",
        "Innodb_row_lock_waits",
        "Threads_connected",
    )
    # Short CPU and memory spikes are normal, so a breach must last this long to fire, and the
    # usage must stay under the limit this long to resolve.
    alert_window_seconds = 300

    def __init__(self, bench: "Bench"):
        self.bench = bench
        self._configurator = MonitorConfigurator(bench)
        self._proc_reader = ProcMetricsReader(bench.path)
        self._system_cpu: float = 0.0
        self._cpu_breakdown: dict[str, float] = {}
        self._proc_cpu: dict[int, float] = {}
        self._network: dict[str, float] = {}
        self._disk_io: dict[str, float] = {}
        self._targets: dict[str, int] | None = None
        self._cpu_before: tuple[dict[str, float], dict[int, float]] | None = None
        self._io_before: tuple[dict[str, int], dict[str, int]] | None = None

    def monitored_targets(self) -> dict[str, int]:
        """The monitored processes, resolved on first use."""
        if self._targets is None:
            self._targets = ProcessResolver(self.bench).resolve()
        return self._targets

    def sample_cpu(self) -> None:
        """Record the CPU counters before the sample window."""
        pids = [pid for pid in self.monitored_targets().values() if psutil.pid_exists(pid)]
        self._cpu_before = (self._cpu_fields(), {pid: self._proc_cpu_seconds(pid) for pid in pids})

    def compute_cpu(self) -> None:
        """Compute the CPU usage over the sample window."""
        assert self._cpu_before is not None, "sample_cpu() must run before compute_cpu()"
        fields_before, proc_before = self._cpu_before
        fields_after = self._cpu_fields()
        delta = {key: fields_after[key] - fields_before[key] for key in fields_after}
        delta_total = sum(delta.values())

        if delta_total > 0:
            percent = lambda ticks: round(ticks / delta_total * 100, 2)  # noqa: E731
            self._cpu_breakdown = {
                "user": percent(delta["user"] + delta["nice"]),
                "system": percent(delta["system"]),
                "iowait": percent(delta["iowait"]),
                "irq": percent(delta["irq"] + delta["softirq"]),
                "other": percent(delta["steal"]),
                "idle": percent(delta["idle"]),
            }
        else:
            self._cpu_breakdown = {
                "user": 0.0,
                "system": 0.0,
                "iowait": 0.0,
                "irq": 0.0,
                "other": 0.0,
                "idle": 100.0,
            }
        self._system_cpu = round(100 - self._cpu_breakdown["idle"], 2)
        self._proc_cpu = {
            pid: self._proc_usage(before, pid, delta_total) for pid, before in proc_before.items()
        }

    def sample_io(self) -> None:
        """Record the network and disk counters before the sample window."""
        self._io_before = (self._net_fields(), self._disk_io_fields())

    def compute_io(self) -> None:
        """Compute the network and disk rates over the sample window."""
        assert self._io_before is not None, "sample_io() must run before compute_io()"
        net_before, disk_before = self._io_before
        net_after, disk_after = self._net_fields(), self._disk_io_fields()
        self._network = {
            "rx_bytes_per_sec": round(
                (net_after["rx_bytes"] - net_before["rx_bytes"]) / CPU_SAMPLE_INTERVAL, 2
            ),
            "tx_bytes_per_sec": round(
                (net_after["tx_bytes"] - net_before["tx_bytes"]) / CPU_SAMPLE_INTERVAL, 2
            ),
        }
        self._disk_io = {
            "read_bytes_per_sec": round(
                (disk_after["read_bytes"] - disk_before["read_bytes"]) / CPU_SAMPLE_INTERVAL,
                2,
            ),
            "write_bytes_per_sec": round(
                (disk_after["write_bytes"] - disk_before["write_bytes"]) / CPU_SAMPLE_INTERVAL,
                2,
            ),
        }

    @property
    def log_path(self) -> Path:
        """The bench metrics log."""
        return self._configurator.log_path

    @property
    def system_log_path(self) -> Path:
        """The system metrics log."""
        return self._configurator.system_log_path

    @property
    def db_log_path(self) -> Path:
        """The database metrics log."""
        return self._configurator.db_log_path

    @property
    def slow_query_log_path(self) -> Path:
        """The slow query log."""
        return self._configurator.slow_query_log_path

    @property
    def alerts_path(self) -> Path:
        """The file with the resource alert state."""
        return self.system_log_path.with_suffix(".alerts")

    def _alert_payload(self, breaches: list[dict]) -> dict[str, typing.Any]:
        """Alert body for the webhook, mail, and Central sinks: event, message, context."""
        crossed = [{key: breach[key] for key in ("limit", "threshold", "reading")} for breach in breaches]
        summary = ", ".join(f"{item['limit']} at {item['reading']}%" for item in crossed)
        return {
            "event": ALERT_EVENT,
            "title": "Resource limit breached",
            "category": "Server",
            "severity": "Warning",
            "action_route": "/insights/analytics",
            "message": f"{self.bench.config.name}: {summary}",
            "context": {
                "bench": self.bench.config.name,
                "time": max(breach["time"] for breach in breaches),
                "sustained_seconds": self.alert_window_seconds,
                "breached_limits": crossed,
            },
        }

    def send_alert_if_required(self, system_record: dict) -> None:
        """A breach that holds for the window fires one alert for all limits it crossed, which resolves once
        usage stays under the limit for the window. A limit turned off drops its alert without a resolution."""
        limits = self.bench.config.resource_limits
        enabled = [name for name in RESOURCE_LIMIT_FIELDS if getattr(limits, name)]
        breaches = self.get_breaches(system_record)
        alerts = AlertLog(self.alerts_path, self.alert_window_seconds)
        alerts.retain(enabled)
        alerts.update(active=breaches, clear=[name for name in enabled if name not in breaches])
        alerts.deliver(
            self.bench, FIRING, lambda names: self._alert_payload(alerts.get_details(names)), grouped=True
        )
        alerts.deliver(self.bench, RESOLVED, self.get_recovered_payload, grouped=True)

    def get_recovered_payload(self, names: list[str]) -> dict[str, typing.Any]:
        """The event that resolves a resource alert."""
        return {
            "event": "resource_limit_recovered",
            "title": "Resource use back under the limit",
            "category": "Server",
            "severity": "Info",
            "action_route": "/insights/analytics",
            "message": f"{self.bench.config.name}: {', '.join(names)} back under the limit",
            "context": {"bench": self.bench.config.name, "time": utc_now(), "recovered_limits": names},
        }

    @staticmethod
    def _readings(system_record: dict) -> dict[str, float]:
        """The readings to compare with the resource limits."""
        return {
            "cpu_usage_limit": system_record["cpu_percent"],
            "memory_usage_limit": system_record["memory"]["percent"],
            "disk_space_limit": system_record["storage"]["disk"]["percent"],
        }

    def get_breaches(self, system_record: dict) -> dict[str, dict]:
        """Each resource limit the readings exceed, with its threshold, reading and time."""
        limits = self.bench.config.resource_limits
        breaches = {}
        for name, reading in self._readings(system_record).items():
            limit = getattr(limits, name)
            if limit and reading > limit:
                breaches[name] = {
                    "limit": name,
                    "threshold": limit,
                    "reading": reading,
                    "time": system_record["time"],
                }
        return breaches

    def collect_system_metrics(self) -> dict:
        """The system metrics record."""
        record = {
            "time": datetime.now(UTC).isoformat(),
            "load_avg": self._load_average(),
            "cpu_percent": self._system_cpu,
            "cpu_breakdown": self._cpu_breakdown,
            "memory": self._memory_usage(),
            "storage": self._storage_usage(),
            "network": self._network,
            "disk_io": self._disk_io,
        }
        self._append(self.system_log_path, record)
        self.send_alert_if_required(record)
        return record

    def collect_database_metrics(self) -> dict | None:
        """One MariaDB sample per host, and per-site SQLite samples. Never crashes the daemon on a bad DB."""
        record = self._collect_mariadb_metrics() if self.bench.config.db_type == "mariadb" else None
        return self._collect_sqlite_metrics() or record

    def _collect_mariadb_metrics(self) -> dict | None:
        """One raw MariaDB status sample for the host."""
        try:
            from pilot.core.database import make_database
            from pilot.core.database.engines import MariaDB

            database = make_database(self.bench.config)
            if not isinstance(database, MariaDB):
                return None
            status = database.get_global_status()
            variables = database.get_global_variables()
        except Exception:
            return None
        record: dict[str, typing.Any] = {"time": datetime.now(UTC).isoformat()}
        for key in self.db_status_keys:
            record[key] = _to_int(status.get(key))
        for key in ("innodb_buffer_pool_size", "max_connections"):
            record[key] = _to_int(variables.get(key))
        record["total_ram_bytes"] = self._memory_usage().get("total_bytes")
        self._append(self.db_log_path, record)
        return record

    def _collect_sqlite_metrics(self) -> dict | None:
        """One sample per SQLite site, from its own database file."""
        from pilot.core.database import make_site_database
        from pilot.core.database.engines import SQLite

        latest = None
        for site in self.bench.sites():
            try:
                if (site.config_file.read().get("db_type") or self.bench.config.db_type) == "sqlite":
                    database = make_site_database(self.bench.path, site.config.name)
                    metrics = database.collect_metrics() if isinstance(database, SQLite) else {}
                    if metrics:
                        latest = {"time": datetime.now(UTC).isoformat(), "bench": self.bench.config.name, "site": site.config.name} | metrics
                        self._append(self.db_log_path, latest)
            except Exception:
                continue
        return latest

    def collect_slow_queries(self) -> None:
        """Append new slow-log rows to the occurrence log. Skips quietly if the
        slow log is off or the DB is unreachable so the daemon never crashes."""
        if self.bench.config.db_type != "mariadb":
            return
        try:
            from pilot.core.database import make_database
            from pilot.core.database.engines import MariaDB
            from pilot.core.database.slow_queries import SlowQueryLog

            database = make_database(self.bench.config)
            if not isinstance(database, MariaDB) or not database.is_slow_log_enabled():
                return
            log = SlowQueryLog(self.slow_query_log_path)
            log.append(database.get_new_slow_queries(since=log.watermark()))
        except Exception:
            return

    def collect_application_metrics(self) -> dict:
        """The process metrics record."""
        processes = []
        for service, pid in self.monitored_targets().items():
            try:
                processes.append(self._process_metrics(service, pid))
            except psutil.NoSuchProcess:
                # Either never started, or exited between resolving the pid and reading it.
                processes.append({"service": service, "pid": pid, "missing": True})

        record = {
            "time": datetime.now(UTC).isoformat(),
            "bench": self.bench.config.name,
            "processes": processes,
        }
        self._append(self.log_path, record)
        return record

    def _proc_usage(self, seconds_before: float, pid: int, delta_total: float) -> float:
        """The CPU percent a process used in the window."""
        try:
            delta = self._proc_cpu_seconds(pid) - seconds_before
        except psutil.NoSuchProcess:
            return 0.0
        return round(delta / delta_total * 100, 2) if delta_total > 0 else 0.0

    def _process_metrics(self, service: str, pid: int) -> dict:
        """The metrics of one process."""
        read_bytes, write_bytes = self._io_bytes(pid)
        return {
            "service": service,
            "pid": pid,
            "state": self._process_state(pid),
            "cpu_percent": self._cpu_percent(pid),
            "memory_rss_bytes": self._proc_memory_bytes(pid),
            "read_bytes": read_bytes,
            "write_bytes": write_bytes,
            "open_fds": self._open_fds(pid),
        }

    def _cpu_percent(self, pid: int) -> float:
        """The computed CPU percent of a process."""
        return self._proc_cpu.get(pid, 0.0)

    def _cpu_fields(self) -> dict[str, float]:
        """The system CPU counters."""
        return self._proc_reader.cpu_fields()

    def _proc_cpu_seconds(self, pid: int) -> float:
        """The CPU seconds a process used."""
        return self._proc_reader.proc_cpu_seconds(pid)

    def _net_fields(self) -> dict[str, int]:
        """The network counters."""
        return self._proc_reader.net_fields()

    def _disk_io_fields(self) -> dict[str, int]:
        """The disk IO counters."""
        return self._proc_reader.disk_io_fields()

    def _process_state(self, pid: int) -> str:
        """The process state."""
        return self._proc_reader.process_state(pid)

    def _proc_memory_bytes(self, pid: int) -> int:
        """The memory a process uses."""
        return self._proc_reader.proc_memory_bytes(pid)

    def _io_bytes(self, pid: int) -> tuple[int, int]:
        """The bytes a process read and wrote."""
        return self._proc_reader.io_bytes(pid)

    def _open_fds(self, pid: int) -> int:
        """The open file count of a process."""
        return self._proc_reader.open_fds(pid)

    def _load_average(self) -> tuple[float, float, float]:
        """The load averages."""
        return self._proc_reader.load_average()

    def _memory_usage(self) -> dict:
        """The memory usage."""
        return self._proc_reader.memory_usage()

    def _disk_usage(self, path: Path) -> dict:
        """The disk usage of a path."""
        return self._proc_reader.disk_usage(path)

    def _storage_usage(self) -> dict:
        """The storage usage."""
        return self._proc_reader.storage_usage()

    @staticmethod
    def _append(path: Path, record: dict) -> None:
        """Append a JSON record to a log."""
        with path.open("a") as log_file:
            log_file.write(json.dumps(record) + "\n")


def _to_int(value: object) -> int:
    """The value as an int, or 0."""
    try:
        return int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0


def _production_monitors() -> list[Monitor]:
    """A monitor for each production bench."""
    from pilot.core.bench import Bench
    return [
        Monitor(bench=Bench(bench_config, bench_path))
        for bench_path, bench_config in Server().benches.iter_configs()
        if bench_config.production.enabled
    ]


def collect_metrics() -> None:
    """One metrics tick across every production bench."""
    monitors = _production_monitors()
    if not monitors:
        return

    for monitor in monitors:
        monitor.sample_cpu()
        monitor.sample_io()
    time.sleep(CPU_SAMPLE_INTERVAL)

    for monitor in monitors:
        monitor.compute_cpu()
        monitor.compute_io()
        monitor.collect_application_metrics()

    # System/MariaDB metrics describe the shared host, not any one bench -
    # collect them once per tick, not once per bench. SQLite is per-site.
    host = monitors[0]
    host.collect_system_metrics()
    mariadb = next((m for m in monitors if m.bench.config.db_type == "mariadb"), None)
    if mariadb is not None:
        mariadb.collect_database_metrics()
    for monitor in monitors:
        if monitor.bench.config.db_type == "sqlite":
            monitor.collect_database_metrics()
    host.collect_slow_queries()


def send_telemetry() -> None:
    """Send Datum what Beacon reads from this server, each 5 minutes. The uptime thread sends `pilot_sites`."""
    from pilot.core.bench.runtime import BenchRuntime

    monitors = _production_monitors()
    if not monitors:
        return

    bench = monitors[0].bench
    if bench.config.central.enabled:
        DatumCredential(bench, bench.config.telemetry.token, on_progress=print).rotate_if_expiring()

    shipper = TelemetryShipper(bench.config.telemetry)
    shipper.add_info()
    shipper.add_database_up(BenchRuntime(bench).is_database_ready)
    shipper.add_filesystems()
    now = datetime.now(UTC)
    shipper.add_backups([monitor.bench.backups.get_recent_history(now) for monitor in monitors])
    shipper.add_central_requests(now)
    shipper.send()
    shipper.send_update_events()


def run_every(interval: float, job: typing.Callable[[], None]) -> None:
    """Run job, then wait interval, forever. A failed tick is logged and the next one runs."""
    while True:
        try:
            job()
        except Exception:
            traceback.print_exc()
        time.sleep(interval)


def update_site_rollups() -> None:
    """Hourly per-site counts, so the Sites list reads a few KB instead of a week of logs."""
    from pilot.core.bench import Bench

    for bench_path, config in Server().benches.iter_configs():
        bench = Bench(config, bench_path)
        for rollup in (UptimeRollup(bench), SiteActivityRollup(bench)):
            try:
                rollup.update()
            except Exception:
                traceback.print_exc()


def main() -> None:
    """Uptime pings and telemetry get their own threads, so a slow metrics tick cannot delay them."""
    threading.Thread(
        target=run_every, args=(UPTIME_INTERVAL, uptime_monitoring.UptimeRunner().run), name="uptime", daemon=True
    ).start()
    threading.Thread(
        target=run_every, args=(ROLLUP_INTERVAL, update_site_rollups), name="rollups", daemon=True
    ).start()
    threading.Thread(
        target=run_every, args=(TELEMETRY_INTERVAL, send_telemetry), name="telemetry", daemon=True
    ).start()
    run_every(METRICS_INTERVAL, collect_metrics)


if __name__ == "__main__":
    main()
