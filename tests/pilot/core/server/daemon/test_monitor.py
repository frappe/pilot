from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from pilot.core.server.daemon import monitor
from pilot.core.server.daemon.monitor import MonitorLease


class MonitorStarts:
    """Stands in for the monitor: each start records the event it got, and fails while `error` is set.
    A failing start first starts a thread that runs until its event is set."""

    def __init__(self) -> None:
        self.events: list[threading.Event] = []
        self.running: list[threading.Event] = []
        self.started_threads: list[threading.Thread] = []
        self.error: Exception | None = None

    def __call__(self, stop: threading.Event) -> list[threading.Thread]:
        self.events.append(stop)
        if self.error is None:
            self.running.append(stop)
            return []
        thread = threading.Thread(target=stop.wait, daemon=True)
        thread.start()
        self.started_threads.append(thread)
        raise self.error


@pytest.fixture
def monitor_starts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MonitorStarts:
    """Patch the lock path and the monitor."""
    starts = MonitorStarts()
    monkeypatch.setattr(monitor, "monitor_lock_path", lambda: tmp_path / "system" / "monitor.lock")
    monkeypatch.setattr(monitor, "start_monitor_threads", starts)
    monkeypatch.setattr(MonitorLease, "retry_seconds", 0.01)
    return starts


def wait_until(condition, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    return condition()


def stop_all(*leases: MonitorLease) -> None:
    for lease in leases:
        lease.stop.set()
        lease.join(5)


def test_one_lease_holds_the_lock_and_another_takes_over_when_it_is_released(
    monitor_starts: MonitorStarts,
) -> None:
    first, second = MonitorLease(threading.Event()), MonitorLease(threading.Event())

    first.start()
    assert wait_until(lambda: len(monitor_starts.events) == 1)
    second.start()
    time.sleep(0.1)

    assert first.is_held and not second.is_held
    assert monitor_starts.events == [first.monitor_threads_stop]

    first.handle.close()  # type: ignore[union-attr]

    assert wait_until(lambda: second.is_held and len(monitor_starts.events) == 2)
    assert monitor_starts.events == [first.monitor_threads_stop, second.monitor_threads_stop]
    stop_all(first, second)


def test_a_set_stop_ends_the_retries(monitor_starts: MonitorStarts) -> None:
    holder = MonitorLease(threading.Event())
    holder.start()
    assert wait_until(lambda: holder.is_held)
    waiting = MonitorLease(threading.Event())
    waiting.start()

    stop_all(waiting)

    assert not waiting.thread.is_alive() and not waiting.is_held
    assert len(monitor_starts.events) == 1
    stop_all(holder)


def test_a_set_stop_ends_the_monitor_threads(monitor_starts: MonitorStarts) -> None:
    lease = MonitorLease(threading.Event())
    lease.start()
    assert wait_until(lambda: len(monitor_starts.events) == 1)

    stop_all(lease)

    assert not lease.thread.is_alive()
    assert monitor_starts.events[0].is_set()


def test_a_monitor_that_fails_to_start_releases_the_lock_to_another_lease(
    monitor_starts: MonitorStarts,
) -> None:
    monitor_starts.error = OSError("cannot create the monitor log directory")
    failed = MonitorLease(threading.Event())
    failed.retry_seconds = 60
    failed.start()
    assert wait_until(lambda: len(monitor_starts.events) == 1)
    assert wait_until(lambda: not failed.is_held)
    monitor_starts.error = None

    other = MonitorLease(threading.Event())
    other.start()

    assert wait_until(lambda: monitor_starts.running == [other.monitor_threads_stop])
    assert other.is_held and not failed.is_held and failed.thread.is_alive()
    monitor_starts.started_threads[0].join(5)
    assert not monitor_starts.started_threads[0].is_alive()
    stop_all(failed, other)


def test_a_monitor_that_fails_to_start_is_tried_again(monitor_starts: MonitorStarts) -> None:
    monitor_starts.error = OSError("cannot create the monitor log directory")
    lease = MonitorLease(threading.Event())
    lease.start()
    assert wait_until(lambda: len(monitor_starts.events) >= 2)

    monitor_starts.error = None

    assert wait_until(lambda: len(monitor_starts.running) == 1)
    assert lease.is_held and monitor_starts.running == [lease.monitor_threads_stop]
    assert all(event.is_set() for event in monitor_starts.events[:-1])
    stop_all(lease)


def test_the_old_monitor_unit_runs_the_monitor_only_while_it_holds_the_lock(
    monitor_starts: MonitorStarts,
) -> None:
    from pilot.core.server.monitoring import main

    holder = MonitorLease(threading.Event())
    holder.try_acquire()
    threading.Thread(target=main, daemon=True).start()
    time.sleep(0.1)
    assert monitor_starts.events == []

    holder.release()
    assert wait_until(lambda: len(monitor_starts.running) == 1)
