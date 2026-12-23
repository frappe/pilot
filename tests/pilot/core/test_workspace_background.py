from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import PropertyMock, patch

import pytest

from pilot.commands.dev.exec import DevExecCommand
from pilot.commands.dev.info import DevInfoCommand
from pilot.commands.dev.start import DevStartCommand
from pilot.core.bench import Bench
from pilot.core.site import Site
from pilot.core.workspace import Workspace
from pilot.core.workspace.background import BackgroundRunner
from pilot.exceptions import BenchError
from pilot.internal.cli.command import command_from_args
from pilot.internal.cli.registry import build_parser
from pilot.managers.processes.local import ProcessManager
from pilot.managers.processes.spawned import PidFile, locked_directory
from tests.pilot.core.test_workspace import benches, make_linked_bench, make_repo

__all__ = ["benches"]


@pytest.fixture
def workspace(tmp_path: Path, benches: Path, monkeypatch: pytest.MonkeyPatch) -> Workspace:
    repo = make_repo(tmp_path / "gameplan")
    bench = make_linked_bench(benches / "dev-gameplan", repo)
    bench.config.write(bench.path)
    workspace = Workspace(repo)
    site = workspace.site.path
    site.mkdir(parents=True)
    (site / "site_config.json").write_text("{}")
    workspace.bench.pids_path.mkdir(parents=True, exist_ok=True)
    workspace.bench.python.parent.mkdir(parents=True, exist_ok=True)
    workspace.bench.python.touch()
    monkeypatch.chdir(repo)
    return workspace


def spawn_script(runner: BackgroundRunner, script: str) -> subprocess.Popen:
    with runner.log_file.open("wb") as log:
        return subprocess.Popen(
            [sys.executable, "-c", script], stdout=log, stderr=log, start_new_session=True
        )


def test_a_failed_background_start_reports_the_end_of_its_log(workspace: Workspace) -> None:
    runner = workspace.background
    process = spawn_script(runner, "print('redis_cache exited with code 1'); raise SystemExit(1)")

    with (
        patch.object(BackgroundRunner, "spawn", return_value=process),
        pytest.raises(BenchError, match="redis_cache exited with code 1"),
    ):
        runner.start(30, lambda message: None)


def test_a_background_start_that_never_answers_is_stopped(workspace: Workspace) -> None:
    runner = workspace.background
    process = spawn_script(runner, "import time; time.sleep(60)")

    with (
        patch.object(BackgroundRunner, "spawn", return_value=process),
        pytest.raises(BenchError, match="did not answer within 1 seconds"),
    ):
        runner.start(1, lambda message: None)

    assert process.poll() is not None


def test_a_leftover_process_answering_the_ping_does_not_count_as_started(workspace: Workspace) -> None:
    runner = workspace.background
    process = spawn_script(runner, "import time; time.sleep(60)")

    with (
        patch.object(BackgroundRunner, "is_healthy", new_callable=PropertyMock, return_value=True),
        pytest.raises(BenchError, match="did not answer"),
    ):
        runner.wait_until_healthy(process, 1)

    process.kill()


def spawn_runner(workspace: Workspace, *arguments: str) -> subprocess.Popen:
    """A process that holds the bench as the development runner does."""
    script = """
import os, pathlib, signal, sys, time
from pilot.managers.processes.spawned import PidFile, locked_directory
pids = pathlib.Path(sys.argv[1])
if len(sys.argv) > 2:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
with locked_directory(pids.parent, 5):
    PidFile(pids / "bench.pid").write(os.getpid())
    print("ready", flush=True)
    time.sleep(60)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(workspace.bench.pids_path), *arguments], stdout=subprocess.PIPE
    )
    assert process.stdout is not None
    process.stdout.readline()
    return process


@pytest.fixture
def pids(workspace: Workspace) -> Path:
    workspace.bench.pids_path.mkdir(parents=True, exist_ok=True)
    return workspace.bench.pids_path


def test_overlapping_starts_run_one_bench(workspace: Workspace, pids: Path) -> None:
    spawned: list[subprocess.Popen] = []

    def spawn(runner: BackgroundRunner, watch: bool) -> subprocess.Popen:
        time.sleep(0.5)
        spawned.append(spawn_runner(workspace))
        return spawned[-1]

    with (
        patch.object(BackgroundRunner, "spawn", autospec=True, side_effect=spawn),
        patch.object(BackgroundRunner, "is_healthy", new_callable=PropertyMock, return_value=True),
    ):
        starts = [
            threading.Thread(
                target=Workspace(workspace.root).background.start, args=(10, lambda message: None)
            )
            for _ in range(2)
        ]
        for start in starts:
            start.start()
        for start in starts:
            start.join()

    assert len(spawned) == 1
    assert spawned[0].poll() is None
    spawned[0].kill()


def test_stop_returns_once_the_runner_is_gone(workspace: Workspace, pids: Path) -> None:
    process = spawn_runner(workspace)

    assert workspace.background.stop() is True

    assert process.wait(timeout=5) == -signal.SIGTERM
    assert workspace.is_running is False
    assert workspace.background.stop() is False


def test_waiting_for_a_running_bench_ends_when_it_dies(workspace: Workspace, pids: Path) -> None:
    process = spawn_runner(workspace)
    threading.Timer(1, process.kill).start()
    started = time.monotonic()

    with (
        patch.object(BackgroundRunner, "is_healthy", new_callable=PropertyMock, return_value=False),
        pytest.raises(BenchError, match="stopped while starting"),
    ):
        workspace.background.start(30, lambda message: None)

    assert time.monotonic() - started < 10
    process.wait()


def test_a_failed_start_that_ignores_sigterm_is_killed(
    workspace: Workspace, pids: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(BackgroundRunner, "stop_timeout_seconds", 1)
    runner = workspace.background
    process = spawn_script(
        runner, "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    )
    leftover = subprocess.Popen(["sleep", "60"], start_new_session=True)
    PidFile(pids / "web.pid").write(leftover.pid)
    threading.Thread(target=leftover.wait, daemon=True).start()

    with (
        patch.object(BackgroundRunner, "spawn", return_value=process),
        pytest.raises(BenchError, match="did not answer within 2 seconds"),
    ):
        runner.start(2, lambda message: None)

    assert process.returncode == -signal.SIGKILL
    assert leftover.wait(timeout=5) == -signal.SIGTERM


def test_drop_stops_what_a_killed_runner_left_behind(workspace: Workspace, pids: Path) -> None:
    leftover = subprocess.Popen(["sleep", "60"], start_new_session=True)
    PidFile(pids / "web.pid").write(leftover.pid)
    threading.Thread(target=leftover.wait, daemon=True).start()

    with patch.object(Site, "drop"), patch.object(Bench, "drop"):
        workspace.drop()

    assert leftover.wait(timeout=5) == -signal.SIGTERM


@pytest.fixture
def web_server(workspace: Workspace) -> Iterator[HTTPServer]:
    """Answers on the bench's web port, which lite mode also uses for realtime."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(self.server.answer)  # type: ignore[attr-defined]

        def log_message(self, *arguments: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.answer = b'{"message": "pong"}'  # type: ignore[attr-defined]
    workspace.bench.config.http_port = server.server_port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with patch.object(Bench, "realtime_port", new_callable=PropertyMock, return_value=server.server_port):
        yield server
    server.shutdown()
    server.server_close()


def test_only_the_ping_of_a_frappe_site_is_healthy(
    workspace: Workspace, web_server: HTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setattr(ProcessManager, "is_launched", True)
    assert workspace.background.is_healthy is True

    web_server.answer = b"<h1>Another server</h1>"  # type: ignore[attr-defined]
    assert workspace.background.is_healthy is False


def test_a_bench_with_a_dead_critical_process_is_not_healthy(
    workspace: Workspace, web_server: HTTPServer, pids: Path
) -> None:
    # Not waited for, so it stays a zombie, as it does until the runner polls it.
    redis = subprocess.Popen(["sleep", "60"], start_new_session=True)
    PidFile(pids / "redis_cache.pid").write(redis.pid)
    (pids / "bench.launched").touch()
    assert workspace.background.is_healthy is True

    redis.kill()
    os.waitid(os.P_PID, redis.pid, os.WEXITED | os.WNOWAIT)

    assert workspace.background.is_healthy is False
    redis.wait()


def test_leftovers_that_answer_do_not_make_a_new_runner_ready(
    workspace: Workspace, web_server: HTTPServer, pids: Path
) -> None:
    """The new runner stops them before it launches its own processes."""
    leftover = subprocess.Popen(["sleep", "60"], start_new_session=True)
    PidFile(pids / "web.pid").write(leftover.pid)
    runner = spawn_runner(workspace)
    assert workspace.is_running is True

    assert workspace.background.is_healthy is False

    for process in (runner, leftover):
        process.kill()
        process.wait()


def test_stop_kills_a_runner_that_ignores_sigterm(
    workspace: Workspace, pids: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(BackgroundRunner, "stop_timeout_seconds", 1)
    process = spawn_runner(workspace, "ignore")

    assert workspace.background.stop() is True

    assert process.wait(timeout=5) == -signal.SIGKILL


def test_stop_waits_for_the_runner_of_a_start_that_just_began(workspace: Workspace, pids: Path) -> None:
    stopped: list[bool] = []
    stop = threading.Thread(target=lambda: stopped.append(Workspace(workspace.root).background.stop()))

    with locked_directory(pids, 0):
        stop.start()
        time.sleep(0.5)
        assert stop.is_alive()
        process = spawn_runner(workspace)
        stop.join(timeout=10)

    assert stopped == [True]
    assert process.wait(timeout=5) == -signal.SIGTERM


def test_stop_does_not_claim_success_while_a_start_has_no_runner(
    workspace: Workspace, pids: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(BackgroundRunner, "stop_timeout_seconds", 0.2)

    with locked_directory(pids, 0), pytest.raises(BenchError, match="being started or deleted"):
        workspace.background.stop()


def test_stop_raises_when_a_process_outlives_its_runner(
    workspace: Workspace, pids: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = spawn_runner(workspace)
    web = subprocess.Popen(["sleep", "60"], start_new_session=True)
    PidFile(pids / "web.pid").write(web.pid)
    monkeypatch.setattr("pilot.managers.processes.local.stop_groups", lambda groups, *_: list(groups))

    with pytest.raises(BenchError, match="could not stop it"):
        workspace.background.stop()

    assert runner.wait(timeout=5) == -signal.SIGTERM
    web.kill()
    web.wait()


def test_stop_raises_when_another_start_took_over(
    workspace: Workspace, pids: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(BackgroundRunner, "stop_timeout_seconds", 1)
    runner = spawn_runner(workspace)
    later: list[subprocess.Popen] = []
    wait_until_gone = BackgroundRunner.wait_until_gone

    def start_another(background: BackgroundRunner, record: tuple[int, str]) -> bool:
        is_gone = wait_until_gone(background, record)
        later.append(spawn_runner(workspace))
        return is_gone

    monkeypatch.setattr(BackgroundRunner, "wait_until_gone", start_another)

    with pytest.raises(BenchError, match="already running"):
        workspace.background.stop()

    assert runner.wait(timeout=5) == -signal.SIGTERM
    assert later[0].poll() is None
    later[0].kill()
    later[0].wait()


def test_stop_raises_when_a_start_takes_over_the_leftovers(
    workspace: Workspace, pids: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(BackgroundRunner, "stop_timeout_seconds", 1)
    (pids / "web.pid").write_text("1 leftover")

    with (
        ProcessManager(workspace.bench).claim(0),
        pytest.raises(BenchError, match="already running"),
    ):
        workspace.background.stop()


def test_waiting_for_another_start_counts_towards_the_timeout(workspace: Workspace, pids: Path) -> None:
    with (
        locked_directory(pids, 0),
        pytest.raises(BenchError, match="did not finish within 1 seconds"),
    ):
        workspace.background.start(1, lambda message: None)


def test_a_bench_that_is_being_started_is_not_dropped(workspace: Workspace, pids: Path) -> None:
    manager = ProcessManager(workspace.bench)
    with (
        manager.claim(0),
        patch.object(Site, "drop") as drop_site,
        pytest.raises(BenchError, match="already running"),
    ):
        workspace.drop()

    drop_site.assert_not_called()


def test_a_bench_that_is_being_dropped_cannot_start(workspace: Workspace, pids: Path) -> None:
    """Also not after the files in the bench are gone, while its directory is still there."""

    def start_during_drop(bench: Bench, *_: object) -> None:
        shutil.rmtree(pids)
        with pytest.raises(BenchError, match="already running"), ProcessManager(bench).claim(0):
            pass
        with pytest.raises(BenchError, match="being deleted"):
            Workspace(workspace.root).background.start(1, lambda message: None)

    with (
        patch.object(Site, "drop"),
        patch.object(Bench, "drop", autospec=True, side_effect=start_during_drop) as drop,
    ):
        workspace.drop()

    drop.assert_called_once()
    assert not pids.exists()


def test_drop_refuses_while_a_leftover_cannot_be_identified(workspace: Workspace, pids: Path) -> None:
    leftover = subprocess.Popen(["sleep", "60"], start_new_session=True)
    # Written by an older Pilot, without the start of the process.
    (pids / "web.pid").write_text(str(leftover.pid))

    with (
        patch.object(Site, "drop") as drop_site,
        pytest.raises(BenchError, match=f"kill -9 -- -{leftover.pid}"),
    ):
        workspace.drop()

    drop_site.assert_not_called()
    assert leftover.poll() is None
    leftover.kill()
    leftover.wait()


def test_a_runner_of_an_older_pilot_is_named_instead_of_waited_for(workspace: Workspace, pids: Path) -> None:
    runner = subprocess.Popen(["sleep", "60"])
    (pids / "bench.pid").write_text(str(runner.pid))

    assert workspace.is_running is True
    for action in (lambda: workspace.background.start(30, lambda message: None), workspace.background.stop):
        with pytest.raises(BenchError, match=f"kill {runner.pid}"):
            action()

    assert runner.poll() is None
    runner.kill()
    runner.wait()


def test_a_bench_whose_setup_failed_can_be_dropped(workspace: Workspace, pids: Path) -> None:
    """A failed setup removes the directories that it created."""
    pids.rmdir()

    with patch.object(Site, "drop"), patch.object(Bench, "drop") as drop:
        workspace.drop()

    drop.assert_called_once()


def test_stop_does_not_kill_a_later_runner_with_the_same_pid(
    workspace: Workspace, pids: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(BackgroundRunner, "stop_timeout_seconds", 1)
    process = spawn_runner(workspace, "ignore")
    earlier = (process.pid, "an earlier start")

    assert workspace.background.wait_until_gone(earlier) is True
    current = PidFile(pids / "bench.pid").record
    assert current is not None
    assert workspace.background.wait_until_gone(current) is False

    process.kill()
    process.wait()


def test_log_lines_are_filtered_and_uncolored(workspace: Workspace) -> None:
    runner = workspace.background
    runner.log_file.write_text("\033[36m[web]\033[0m one\n[redis] two\n\033[36m[web]\033[0m three\n")

    assert runner.get_log_lines(1, r"^\[web\]") == ["[web] three"]
    assert runner.get_log_lines(10) == ["[web] one", "[redis] two", "[web] three"]
    with pytest.raises(BenchError, match="Invalid pattern"):
        runner.get_log_lines(10, "(")


def test_exec_runs_the_program_with_the_bench_environment(
    workspace: Workspace, capfd: pytest.CaptureFixture
) -> None:
    program = workspace.bench.env_path / "bin" / "bench-tool"
    program.write_text('#!/bin/sh\necho "$FRAPPE_BENCH_PATH $1"\nexit 7\n')
    program.chmod(0o755)

    with pytest.raises(SystemExit) as exit_info:
        DevExecCommand(args=("--", "bench-tool", "-b")).run()

    assert exit_info.value.code == 7
    assert capfd.readouterr().out == f"{workspace.bench.path} -b\n"


def test_info_as_json_names_the_ports_in_use(workspace: Workspace, capsys: pytest.CaptureFixture) -> None:
    DevInfoCommand(json=True).run()

    details = json.loads(capsys.readouterr().out)
    config = workspace.bench.config
    assert details["ports"]["web"] == config.http_port
    assert details["ports"]["realtime"] == workspace.bench.realtime_port
    assert details["is_running"] is False
    assert details["is_healthy"] is False
    assert os.path.isfile(details["site_config"])


@pytest.mark.parametrize("watch", [True, False])
def test_a_start_without_watch_leaves_the_setting_in_bench_toml(workspace: Workspace, watch: bool) -> None:
    workspace.bench.config.watch_apps_js = True
    workspace.bench.config.write(workspace.bench.path)
    started = []

    with patch.object(
        Bench,
        "start",
        autospec=True,
        side_effect=lambda bench, *_, **__: started.append(bench.config.watch_apps_js),
    ):
        workspace.start(watch=watch)

    assert started == [watch]
    assert Workspace(workspace.root).bench.config.watch_apps_js is True


def test_the_background_process_runs_in_the_foreground(workspace: Workspace) -> None:
    """Without the flag, every start would spawn another start."""
    with patch.object(subprocess, "Popen") as popen:
        workspace.background.spawn(watch=False)

    arguments = popen.call_args.args[0][2:]
    command = command_from_args(DevStartCommand, build_parser("dev").parse_args(arguments), None)
    assert isinstance(command, DevStartCommand)
    assert command.foreground is True
    assert command.watch is False
