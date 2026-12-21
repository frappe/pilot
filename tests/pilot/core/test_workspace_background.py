from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import PropertyMock, patch

import pytest

from pilot.commands.dev.exec import DevExecCommand
from pilot.commands.dev.info import DevInfoCommand
from pilot.commands.dev.start import DevStartCommand
from pilot.core.bench import Bench
from pilot.core.workspace import Workspace
from pilot.core.workspace.background import BackgroundRunner
from pilot.exceptions import BenchError
from pilot.internal.cli.command import command_from_args
from pilot.internal.cli.registry import build_parser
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

    with (
        patch.object(BackgroundRunner, "is_healthy", new_callable=PropertyMock, return_value=True),
        pytest.raises(BenchError, match="did not answer"),
    ):
        runner.wait_until_healthy(None, 1)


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
        side_effect=lambda bench, *_: started.append(bench.config.watch_apps_js),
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
