from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from pilot.core.server.daemon import monitor
from pilot.core.server.daemon.monitor import MonitorLease


@pytest.fixture
def monitor_starts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[threading.Event]:
    """Patch the lock path and the monitor; each start records the stop event it got."""
    starts: list[threading.Event] = []

    def start_monitor_threads(stop: threading.Event) -> list[threading.Thread]:
        starts.append(stop)
        return []

    monkeypatch.setattr(monitor, "monitor_lock_path", lambda: tmp_path / "system" / "monitor.lock")
    monkeypatch.setattr(monitor, "start_monitor_threads", start_monitor_threads)
    monkeypatch.setattr(MonitorLease, "retry_seconds", 0.01)
    return starts


def wait_until(condition, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


def test_one_lease_holds_the_lock_and_another_takes_over_when_it_is_released(
    monitor_starts: list[threading.Event],
) -> None:
    first_stop, second_stop = threading.Event(), threading.Event()
    first, second = MonitorLease(first_stop), MonitorLease(second_stop)

    first.start()
    first.join(5)
    second.start()
    time.sleep(0.1)

    assert first.is_held and not second.is_held
    assert monitor_starts == [first_stop]

    first.handle.close()  # type: ignore[union-attr]

    assert wait_until(lambda: second.is_held)
    second.join(5)
    assert monitor_starts == [first_stop, second_stop]
    second.handle.close()  # type: ignore[union-attr]


def test_a_set_stop_ends_the_retries(monitor_starts: list[threading.Event]) -> None:
    holder = MonitorLease(threading.Event())
    holder.start()
    holder.join(5)
    stop = threading.Event()
    waiting = MonitorLease(stop)
    waiting.start()

    stop.set()
    waiting.join(5)

    assert not waiting.thread.is_alive() and not waiting.is_held
    assert len(monitor_starts) == 1
    holder.handle.close()  # type: ignore[union-attr]
