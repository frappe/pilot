from __future__ import annotations

import typing
from pathlib import Path

from pilot.config.monitor import (
    bench_log_path,
    db_log_path,
    slow_query_log_path,
    system_log_path,
)
from pilot.exceptions import BenchError
from pilot.managers.platform import HostPlatform

if typing.TYPE_CHECKING:
    from pilot.core.bench import Bench


class MonitorConfigurator:
    """The host monitor's log files. A bench's Pilot daemon runs the monitor for the whole host."""

    def __init__(self, bench: "Bench | None" = None):
        self.bench = bench

    @property
    def log_path(self) -> Path:
        """The bench metrics log."""
        return bench_log_path(self._require_bench().config.name)

    @property
    def system_log_path(self) -> Path:
        """The system metrics log."""
        return system_log_path()

    @property
    def db_log_path(self) -> Path:
        """The database metrics log."""
        return db_log_path()

    @property
    def slow_query_log_path(self) -> Path:
        """The slow query log."""
        return slow_query_log_path()

    def setup(self) -> None:
        """Create the bench metrics log directory; raise unless the host runs Linux."""
        if not HostPlatform().is_linux:
            raise BenchError("Monitoring is only supported on linux based machines.")

        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def _require_bench(self) -> "Bench":
        """The bench; fail when none was given."""
        assert self.bench is not None, "MonitorConfigurator needs a bench for this operation"
        return self.bench
