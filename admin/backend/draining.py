from __future__ import annotations

import threading

_draining = threading.Event()


def is_draining() -> bool:
    """Whether this worker is stopping. Live streams end then and the browser reconnects."""
    return _draining.is_set()


def start_draining() -> None:
    """Mark the Admin as draining, so live event streams end."""
    _draining.set()
