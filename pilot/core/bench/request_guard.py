from __future__ import annotations

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.core.bench.settings import BenchSettings
from pilot.internal import request_guard
from pilot.internal.atomic_file import atomic_write_private_text

if TYPE_CHECKING:
    from pilot.core.bench import Bench


class BenchRequestGuard:
    """Makes sure that the web process checks the VPN rules for `cmd`, as nginx cannot read a request body."""

    def __init__(self, bench: Bench) -> None:
        self.bench = bench

    @property
    def receipt_path(self) -> Path:
        """Holds the version of the check that the last restart loaded."""
        return self.bench.path / ".request-guard-loaded"

    def ensure_loaded(self) -> None:
        """Restart the web process once, unless it already runs the current check."""
        version = hashlib.sha256(Path(request_guard.__file__).read_bytes()).hexdigest()
        if self.receipt_path.is_file() and self.receipt_path.read_text() == version:
            return
        settings = BenchSettings(self.bench)
        settings.regenerate_configs()
        settings.restart_running_workload()
        # Written last: a failed restart must be tried again on the next save.
        atomic_write_private_text(self.receipt_path, version)
