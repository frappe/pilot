from __future__ import annotations

import signal
import socket
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from pilot.core.server.daemon import HANDLED_SIGNALS, PilotDaemon
from pilot.core.server.daemon.restart import RestartWatch
from pilot.core.server.daemon.web import SOCKET_FDS_VARIABLE, Traffic


class FakeWeb:
    def __init__(self) -> None:
        self.stops: list[bool] = []
        self.finish_timeouts: list[float | None] = []
        self.socket_closes = 0
        self.socket = None
        self.while_finishing: Callable[[], None] = lambda: None

    def stop(self, force: bool = False) -> None:
        self.stops.append(force)

    def serve(self, on_signal: Callable) -> None:
        pass

    def finish_requests(self, timeout: float | None, stop: threading.Event) -> None:
        self.while_finishing()
        if not stop.is_set():
            self.finish_timeouts.append(timeout)

    def close_socket(self) -> None:
        self.socket_closes += 1


class FakeWorker:
    def __init__(self, alive: bool) -> None:
        self.alive = alive
        self.joins = 0

    def is_alive(self) -> bool:
        return self.alive

    def join(self, timeout: float | None = None) -> None:
        self.joins += 1


def watch(traffic: Traffic, has_active_task: bool = False) -> RestartWatch:
    return RestartWatch(traffic, threading.Event(), lambda: has_active_task, 5000, 600.0)


def served(requests: int, idle_seconds: float = 0.0) -> Traffic:
    traffic = Traffic()
    traffic.requests = requests
    traffic.last_request = time.monotonic() - idle_seconds
    return traffic


@pytest.mark.parametrize(
    ("traffic", "is_due"),
    [
        (served(5000), True),
        (served(1, idle_seconds=601), True),
        (served(1, idle_seconds=30), False),
        (served(0, idle_seconds=10_000), False),
    ],
    ids=["limit reached", "idle after work", "recently used", "never used"],
)
def test_restart_is_due_at_the_limit_or_idle_after_work(traffic: Traffic, is_due: bool) -> None:
    assert watch(traffic).is_restart_due is is_due


def test_no_restart_with_a_request_in_flight_work_running_or_a_task_active() -> None:
    busy = served(5000)
    busy.in_flight = 1
    working = served(5000)
    working.running_work = 1

    assert not watch(busy).is_restart_due
    assert not watch(working).is_restart_due
    assert not watch(served(5000), has_active_task=True).is_restart_due


@pytest.fixture
def daemon(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PilotDaemon:
    daemon = PilotDaemon(tmp_path)
    daemon.web = FakeWeb()  # type: ignore[assignment]
    monkeypatch.setattr(daemon, "stop_work", lambda: None)
    monkeypatch.setattr(PilotDaemon, "has_active_task", False)
    return daemon


def test_sighup_is_ignored_while_a_task_runs(daemon: PilotDaemon, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PilotDaemon, "has_active_task", True)

    daemon.drain(signal.SIGHUP)

    assert not daemon.draining.is_set()
    assert not daemon.restarting.is_set()
    assert daemon.web.stops == []  # type: ignore[union-attr]


def test_sighup_drains_for_a_restart_and_keeps_the_sockets(daemon: PilotDaemon) -> None:
    daemon.drain(signal.SIGHUP)

    assert daemon.draining.is_set() and daemon.restarting.is_set()
    assert daemon.web.stops == [False]  # type: ignore[union-attr]
    assert daemon.web.socket_closes == 0  # type: ignore[union-attr]


def test_an_exit_signal_closes_the_sockets(daemon: PilotDaemon) -> None:
    daemon.drain(signal.SIGTERM)

    assert daemon.draining.is_set() and not daemon.restarting.is_set()
    assert daemon.web.socket_closes == 1  # type: ignore[union-attr]


def test_an_exit_signal_beats_a_pending_restart_without_cutting_requests(daemon: PilotDaemon) -> None:
    daemon.drain(signal.SIGHUP)
    daemon.drain(signal.SIGTERM)

    assert not daemon.restarting.is_set()
    assert daemon.web.stops == [False, False]  # type: ignore[union-attr]
    assert daemon.web.socket_closes == 1  # type: ignore[union-attr]


def test_a_second_exit_signal_stops_at_once(daemon: PilotDaemon, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(daemon, "exit_now", lambda: None)
    daemon.drain(signal.SIGTERM)
    daemon.drain(signal.SIGHUP)
    daemon.drain(signal.SIGINT)
    daemon.finish()

    assert not daemon.restarting.is_set()
    assert daemon.web.stops == [False, True]  # type: ignore[union-attr]
    # A request busy on its thread does not hold the exit.
    assert daemon.web.finish_timeouts == []  # type: ignore[union-attr]


def test_a_second_exit_signal_during_the_wait_for_requests_exits_without_joining(
    daemon: PilotDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcomes: list[str] = []
    monkeypatch.setattr(daemon, "exit_now", lambda: outcomes.append("exit"))
    daemon.worker = FakeWorker(alive=False)  # type: ignore[assignment]
    daemon.web.while_finishing = lambda: daemon.drain(signal.SIGTERM)  # type: ignore[union-attr]
    daemon.drain(signal.SIGTERM)

    daemon.finish()

    assert daemon.stopping_now.is_set()
    assert outcomes == ["exit"]
    assert daemon.worker.joins == 0  # type: ignore[attr-defined]


def test_a_sighup_loses_to_an_exit_signal_that_arrived_during_its_task_check(
    daemon: PilotDaemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    def exit_signal_meanwhile(self: PilotDaemon) -> bool:
        self.draining.set()
        return False

    monkeypatch.setattr(PilotDaemon, "has_active_task", property(exit_signal_meanwhile))

    daemon.drain(signal.SIGHUP)

    assert not daemon.restarting.is_set()
    assert daemon.web.stops == []  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("restarting", "worker_alive", "outcome"),
    [
        (True, False, "reexec"),
        (True, True, "exit"),
        (False, True, "exit"),
        (False, False, "exit"),
    ],
)
def test_finish_execs_only_for_a_restart_without_a_running_task(
    daemon: PilotDaemon,
    monkeypatch: pytest.MonkeyPatch,
    restarting: bool,
    worker_alive: bool,
    outcome: str,
) -> None:
    outcomes: list[str] = []
    monkeypatch.setattr(daemon, "reexec", lambda: outcomes.append("reexec"))
    monkeypatch.setattr(daemon, "exit_now", lambda: outcomes.append("exit"))
    daemon.worker = FakeWorker(worker_alive)  # type: ignore[assignment]
    if restarting:
        daemon.restarting.set()

    daemon.finish()

    assert outcomes == [outcome]
    # Running requests finish before the process is replaced or leaves; only a restart bounds the wait.
    assert daemon.web.finish_timeouts == [daemon.drain_seconds if restarting else None]  # type: ignore[union-attr]


def test_a_daemon_that_cannot_listen_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import pilot.core.server.daemon as daemon_module
    from pilot.config import BenchConfig

    taken = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    taken.bind(("127.0.0.1", 0))
    taken.listen()
    config = SimpleNamespace(admin=SimpleNamespace(internal_port=taken.getsockname()[1]))
    monkeypatch.setattr(BenchConfig, "read", lambda root, validate: config)
    monkeypatch.setattr(daemon_module, "AdminApp", lambda *arguments: None)
    monkeypatch.setattr(PilotDaemon, "start_work", lambda self: pytest.fail("work started without a socket"))

    with pytest.raises(SystemExit, match="cannot listen"):
        PilotDaemon(tmp_path).run()
    taken.close()


@pytest.fixture
def broken_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import pilot.core.server.daemon as daemon_module

    (tmp_path / "bench.toml").write_text("[admin]\nport = 47190\nenabled = tru\n")
    monkeypatch.setattr(daemon_module, "AdminApp", lambda *arguments: None)
    return tmp_path


def test_an_unreadable_config_serves_on_the_inherited_socket(
    broken_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inherited = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    inherited.bind(("127.0.0.1", 0))
    inherited.listen()
    monkeypatch.setenv(SOCKET_FDS_VARIABLE, str(inherited.fileno()))

    web = PilotDaemon(broken_config).get_web_server()

    assert web.socket.fileno() == inherited.fileno()
    web.close_socket()
    inherited.detach()


@pytest.mark.parametrize("is_missing", [False, True], ids=["unparsable", "missing"])
def test_an_unreadable_config_without_an_inherited_socket_exits(
    broken_config: Path, monkeypatch: pytest.MonkeyPatch, is_missing: bool
) -> None:
    monkeypatch.delenv(SOCKET_FDS_VARIABLE, raising=False)
    monkeypatch.delenv("LISTEN_FDS", raising=False)
    if is_missing:
        (broken_config / "bench.toml").unlink()

    with pytest.raises(SystemExit, match="has no port"):
        PilotDaemon(broken_config).get_web_server()


@pytest.fixture
def signals() -> Iterator[None]:
    """Restore the handlers and the signal mask, dropping a signal left pending."""
    handlers = {number: signal.getsignal(number) for number in HANDLED_SIGNALS}
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])
    yield
    for number in HANDLED_SIGNALS:
        signal.signal(number, signal.SIG_IGN)
    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    for number, handler in handlers.items():
        signal.signal(number, handler)


def blocked_signals() -> set[int]:
    return set(signal.pthread_sigmask(signal.SIG_BLOCK, [])) & set(HANDLED_SIGNALS)


def run_starting_with(daemon: PilotDaemon, monkeypatch: pytest.MonkeyPatch, start_work: Callable) -> None:
    web = daemon.web
    monkeypatch.setattr(daemon, "get_web_server", lambda: web)
    monkeypatch.setattr(daemon, "start_work", start_work)
    monkeypatch.setattr(daemon, "finish", lambda: None)
    daemon.run()
    daemon.draining.set()


def test_signals_pending_from_the_previous_image_are_unblocked_before_any_thread_starts(
    daemon: PilotDaemon, monkeypatch: pytest.MonkeyPatch, signals: None
) -> None:
    thread_masks: list[set[int]] = []

    def start_work() -> None:
        thread = threading.Thread(target=lambda: thread_masks.append(blocked_signals()))
        thread.start()
        thread.join()
        assert not daemon.draining.is_set(), "a signal during start-up drained before start-up ended"

    signal.pthread_sigmask(signal.SIG_BLOCK, HANDLED_SIGNALS)
    signal.pthread_kill(threading.main_thread().ident or 0, signal.SIGHUP)
    signal.pthread_kill(threading.main_thread().ident or 0, signal.SIGTERM)

    run_starting_with(daemon, monkeypatch, start_work)

    assert thread_masks == [set()] and blocked_signals() == set()
    # The exit signal wins over the SIGHUP.
    assert daemon.draining.is_set() and not daemon.restarting.is_set()
    assert daemon.web.socket_closes == 1  # type: ignore[union-attr]


def test_a_sighup_during_start_up_restarts_once_start_up_is_complete(
    daemon: PilotDaemon, monkeypatch: pytest.MonkeyPatch, signals: None
) -> None:
    def start_work() -> None:
        signal.raise_signal(signal.SIGHUP)
        assert not daemon.draining.is_set(), "a signal during start-up drained before start-up ended"

    run_starting_with(daemon, monkeypatch, start_work)

    assert daemon.restarting.is_set()
    assert daemon.web.stops == [False]  # type: ignore[union-attr]


def test_the_exec_keeps_signals_blocked_and_pending(
    daemon: PilotDaemon, monkeypatch: pytest.MonkeyPatch, signals: None
) -> None:
    import pilot.core.server.daemon as daemon_module

    masks: list[set[int]] = []
    monkeypatch.setattr(
        daemon_module, "keep_socket_across_exec", lambda *arguments: masks.append(blocked_signals())
    )
    monkeypatch.setattr(daemon_module.os, "execv", lambda *arguments: None)
    daemon.handle_signals()
    daemon.finish_startup()
    daemon.restarting.set()

    daemon.reexec()
    signal.raise_signal(signal.SIGTERM)

    assert masks == [set(HANDLED_SIGNALS)]
    assert signal.SIGTERM in signal.sigpending()
    assert not daemon.draining.is_set()


def test_an_exit_signal_just_before_the_exec_exits_and_keeps_no_socket(
    daemon: PilotDaemon, monkeypatch: pytest.MonkeyPatch, signals: None
) -> None:
    import pilot.core.server.daemon as daemon_module

    def exit_now() -> None:
        raise SystemExit(0)

    kept: list[object] = []
    monkeypatch.setattr(daemon_module, "keep_socket_across_exec", lambda *arguments: kept.append(arguments))
    monkeypatch.setattr(daemon, "exit_now", exit_now)

    with pytest.raises(SystemExit):
        daemon.reexec()

    assert kept == []


def test_an_unreadable_task_state_counts_as_active(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pilot.managers.task import TaskActivityReader

    def unreadable(self) -> None:
        raise OSError("tasks directory unreadable")

    monkeypatch.setattr(TaskActivityReader, "read", unreadable)
    assert PilotDaemon(tmp_path).has_active_task


def test_a_worker_whose_thread_ended_starts_again_until_the_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pilot.internal.tasks.worker import task_workers

    starts: list[Path] = []
    monkeypatch.setattr(task_workers, "start", lambda root: starts.append(root) or FakeWorker(alive=True))
    daemon = PilotDaemon(tmp_path)
    daemon.worker_check_seconds = 0.01
    watch = threading.Thread(target=daemon.keep_workers_alive, daemon=True)

    watch.start()
    deadline = time.monotonic() + 5
    while len(starts) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    daemon.draining.set()
    watch.join(timeout=5)

    assert starts[:2] == [tmp_path, tmp_path]
    assert not watch.is_alive()
    assert daemon.has_live_worker
