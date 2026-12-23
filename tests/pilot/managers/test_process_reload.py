"""Tests for reloading the dev bench's web process without touching admin."""

from __future__ import annotations

import ctypes
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY

import pytest

from pilot.exceptions import BenchError
from pilot.managers.processes.definitions import ProcessDefinition
from pilot.managers.processes.local import ProcessManager
from pilot.managers.processes.spawned import (
    RUNNER_VARIABLE,
    WIZARD_VARIABLE,
    PidFile,
    find_pids,
    is_group_running,
    parse_elapsed_time,
    parse_process_arguments,
    read_ps,
    read_start,
    stop_groups,
)
from tests.pilot.managers.test_managers_extra import make_bench


def _manager(tmp_path: Path, monkeypatch) -> ProcessManager:
    bench = make_bench(tmp_path)
    bench.pids_path.mkdir(parents=True, exist_ok=True)
    manager = ProcessManager(bench)
    monkeypatch.setattr(manager, "_clear_frappe_cache", lambda: None)
    return manager


def test_reload_workers_is_a_noop_when_the_bench_is_stopped(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)

    manager.reload_workers(web_only=True)

    assert not manager.reload_request_file.exists()


def test_reload_workers_queues_a_web_request(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    monkeypatch.setattr(manager, "is_running", lambda: True)

    manager.reload_workers(web_only=True)

    assert manager.reload_request_file.read_text() == "web"


def _definition(name: str) -> ProcessDefinition:
    return ProcessDefinition(name=name, argv=["true"], log_file=Path("/dev/null"))


def test_reload_request_restarts_web_but_not_admin(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    definitions = {name: _definition(name) for name in ("web", "admin")}
    manager._procs = {name: subprocess.Popen(["sleep", "30"]) for name in definitions}
    originals = {name: proc.pid for name, proc in manager._procs.items()}

    terminated: list[int] = []
    monkeypatch.setattr(manager, "_terminate", lambda proc: not terminated.append(proc.pid))
    monkeypatch.setattr(manager, "_spawn", lambda pd: manager._procs.__setitem__(pd.name, "restarted"))

    manager.reload_request_file.write_text("web")
    manager._apply_reload_request(definitions)

    assert terminated == [originals["web"]]
    assert manager._procs["web"] == "restarted"
    assert manager._procs["admin"].pid == originals["admin"]
    assert not manager.reload_request_file.exists()

    for proc in manager._procs.values():
        if isinstance(proc, subprocess.Popen):
            proc.kill()


def test_workload_reload_skips_admin_and_redis(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    names = ("web", "socketio", "worker_default_1", "admin", "admin-ui", "redis_cache", "redis_queue")
    definitions = {name: _definition(name) for name in names}
    manager._procs = dict.fromkeys(definitions, "running")

    restarted: list[str] = []
    monkeypatch.setattr(manager, "_terminate", lambda proc: True)
    monkeypatch.setattr(manager, "_spawn", lambda pd: restarted.append(pd.name))

    manager.reload_request_file.write_text("workload")
    manager._apply_reload_request(definitions)

    assert restarted == ["web", "socketio", "worker_default_1"]


def test_tasks_that_change_bench_apps_declare_a_single_reload_callback() -> None:
    """One reload per task, not one per app - installing an app plus its
    dependencies must not restart the workload several times."""
    from unittest.mock import MagicMock

    from pilot.tasks.callbacks import task_callbacks_for
    from pilot.tasks.get_app import GetAppTask
    from pilot.tasks.remove_app import RemoveAppTask
    from pilot.tasks.switch_branch import SwitchBranchTask

    tasks = [
        GetAppTask(bench=MagicMock(), bench_root=Path("/tmp/bench"), repo="lms"),
        RemoveAppTask(bench=MagicMock(), bench_root=Path("/tmp/bench"), name="lms"),
        SwitchBranchTask(bench=MagicMock(), bench_root=Path("/tmp/bench"), name="lms", branch="main"),
    ]

    for task in tasks:
        assert task_callbacks_for(task)["on_success"] == {
            "operation": "reload-workers",
            "args": {"web_only": False},
        }


def test_site_app_tasks_clear_the_site_cache_instead_of_reloading() -> None:
    """The app is already importable, so a restart buys nothing over a cache clear."""
    from unittest.mock import MagicMock

    from pilot.tasks.callbacks import task_callbacks_for
    from pilot.tasks.install_app import InstallAppTask
    from pilot.tasks.uninstall_app import UninstallAppTask

    for task in (
        InstallAppTask(bench=MagicMock(), bench_root=Path("/tmp/bench"), site="a.local", app="lms"),
        UninstallAppTask(bench=MagicMock(), bench_root=Path("/tmp/bench"), site="a.local", app="lms"),
    ):
        assert "on_success" not in task_callbacks_for(task)


def test_reload_workers_callback_is_registered() -> None:
    from pilot.internal.tasks.callbacks import CallbackOperations

    assert CallbackOperations.validate({"operation": "reload-workers", "args": {"web_only": False}}) == {
        "operation": "reload-workers",
        "args": {"web_only": False},
    }


def test_reload_workers_callback_reloads_the_bench(tmp_path: Path, monkeypatch) -> None:
    from pilot.core.bench import Bench
    from pilot.internal.tasks.callbacks import CallbackOperations

    make_bench(tmp_path).config.write(tmp_path)
    scopes: list[tuple[bool, bool]] = []
    monkeypatch.setattr(
        Bench, "reload_workers", lambda self, web_only=False, raises=False: scopes.append((web_only, raises))
    )

    CallbackOperations({"bench_root": str(tmp_path)}).run(
        {"operation": "reload-workers", "args": {"web_only": False}}
    )

    assert scopes == [(False, True)]


def test_get_and_install_reloads_before_installing_on_the_site(tmp_path: Path) -> None:
    """install-app enqueues jobs importing the new app, so the workers have to
    restart first - reloading only after the task leaves them crashing on import."""
    from unittest.mock import MagicMock, call, patch

    from pilot.tasks.get_and_install_app import GetAndInstallAppTask

    task = GetAndInstallAppTask(
        bench=MagicMock(), bench_root=tmp_path, marketplace_app="erpnext", site="a.local"
    )
    order = MagicMock()
    task.bench.reload_workers = order.reload

    with (
        patch.object(task, "fetch", return_value=MagicMock()),
        patch.object(task, "install_on_sites", order.install),
    ):
        task.run()

    assert order.mock_calls == [call.reload(raises=True), call.install(ANY)]


def test_stop_all_stops_redis_after_the_workload(tmp_path: Path, monkeypatch) -> None:
    """Redis outlives its clients; killing it first makes them log a lost connection."""
    manager = _manager(tmp_path, monkeypatch)
    manager._procs = dict.fromkeys(("web", "redis_cache", "admin", "redis_queue"), "running")

    waves: list[list[str]] = []
    monkeypatch.setattr(manager, "_stop_group", lambda names: waves.append(names))

    manager._stop_all()

    assert waves == [["web", "admin"], ["redis_cache", "redis_queue"]]


def test_dev_child_cannot_consume_the_launchers_script_input(tmp_path: Path) -> None:
    output = tmp_path / "child-input"
    script = """
import sys
from pathlib import Path
from types import SimpleNamespace
from pilot.managers.processes.definitions import ProcessDefinition
from pilot.managers.processes.local import ProcessManager

bench = SimpleNamespace(config=SimpleNamespace(watch_admin_js=False), pids_path=Path(sys.argv[1]), path=Path(sys.argv[1]))
manager = ProcessManager(bench)
definition = ProcessDefinition(
    name="probe",
    argv=[sys.executable, "-c",
          "import sys; from pathlib import Path; Path(sys.argv[1]).write_text(sys.stdin.read())",
          sys.argv[2]],
    log_file=Path(sys.argv[1]) / "probe.log",
)
manager._spawn(definition)
assert manager._procs["probe"].wait(timeout=5) == 0
"""
    subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), str(output)],
        input="remaining migration script\n",
        text=True,
        capture_output=True,
        timeout=10,
        check=True,
    )

    assert output.read_text() == ""


def test_spawn_skips_a_noncritical_process_that_cannot_launch(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    missing = ProcessDefinition(
        name="app-x", argv=["true"], log_file=Path("/dev/null"), working_dir=tmp_path / "gone", critical=False
    )

    manager._spawn(missing)

    assert "app-x" not in manager._procs


def test_failed_critical_launch_stops_the_running_processes(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    running = subprocess.Popen(["sleep", "30"], start_new_session=True)
    manager._procs = {"web": running}
    missing = ProcessDefinition(
        name="x", argv=["true"], log_file=Path("/dev/null"), working_dir=tmp_path / "gone"
    )
    sigterm = signal.getsignal(signal.SIGTERM)

    with pytest.raises(OSError):
        manager._run_processes([missing])

    assert running.poll() is not None
    assert signal.getsignal(signal.SIGTERM) is sigterm


def _pretend_reuse(pid_file: Path) -> None:
    """Record another start, as if the pid had belonged to an earlier process a moment ago."""
    pid = pid_file.read_text().splitlines()[0]
    pid_file.write_text(f"{pid}\nan earlier start\n")


def _leftover(manager: ProcessManager, name: str) -> subprocess.Popen:
    process = subprocess.Popen(["sleep", "30"], start_new_session=True)
    PidFile(manager.bench.pids_path / f"{name}.pid").write(process.pid)
    return process


def test_processes_of_a_killed_runner_are_stopped(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    leftovers = [_leftover(manager, name) for name in ("web", "redis_cache")]
    # The test is their parent, so they stay zombies until something waits for them.
    for process in leftovers:
        threading.Thread(target=process.wait, daemon=True).start()

    assert manager.stop_orphans() is True

    assert all(process.wait(timeout=5) == -signal.SIGTERM for process in leftovers)
    assert not list(manager.bench.pids_path.glob("*.pid"))
    assert manager.stop_orphans() is False


def test_an_unrelated_process_that_reused_a_pid_is_left_alone(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    process = _leftover(manager, "web")
    _pretend_reuse(manager.bench.pids_path / "web.pid")

    assert manager.stop_orphans() is False

    assert process.poll() is None
    process.kill()


def test_a_reused_runner_pid_is_neither_running_nor_stopped(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    process = _leftover(manager, "bench")
    _pretend_reuse(manager.pid_file)

    assert manager.is_running() is False
    with pytest.raises(BenchError, match="not running"):
        manager.stop()

    assert process.poll() is None
    process.kill()


@pytest.mark.parametrize("pid", ["0", "-1", "", "x"])
def test_an_invalid_runner_pid_is_not_running(tmp_path: Path, monkeypatch, pid: str) -> None:
    manager = _manager(tmp_path, monkeypatch)
    manager.pid_file.write_text(pid)

    assert manager.is_running() is False


def test_a_second_runner_leaves_the_first_ones_processes_alone(tmp_path: Path, monkeypatch) -> None:
    first = _manager(tmp_path, monkeypatch)
    second = ProcessManager(first.bench)
    second.claim_timeout_seconds = 0

    with first.claim(0):
        PidFile(first.pid_file).write(os.getpid())
        web = _leftover(first, "web")
        with pytest.raises(BenchError, match="already running"):
            second.start()
        assert second.stop_orphans() is False
        assert second.is_running() is True

    assert web.poll() is None
    web.kill()


def _listen(port: int, *arguments: str, **environment: str) -> subprocess.Popen:
    script = f"""
import socket, time
server = socket.create_server(("127.0.0.1", {port}))
print("ready", flush=True)
time.sleep(60)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, *arguments],
        stdout=subprocess.PIPE,
        env={**os.environ, **environment},
    )
    assert process.stdout is not None
    assert process.stdout.readline()
    return process


def _free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as server:
        return server.getsockname()[1]


def test_stop_without_a_runner_only_stops_its_own_wizard(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    config = manager.bench.config
    config.http_port, config.admin.port = _free_port(), _free_port()
    root = str(manager.bench.path)
    command = ["-m", "admin.backend.run_server", "--bench-root"]
    others = [
        _listen(config.http_port),
        _listen(_free_port(), *command, "/elsewhere", "--wizard", **{WIZARD_VARIABLE: "/elsewhere"}),
        # For example a shell whose script mentions the wizard.
        _listen(_free_port(), *command, root, "--wizard"),
        # An argument that looks like the variable.
        _listen(_free_port(), *command, root, "--wizard", f"{WIZARD_VARIABLE}={root}"),
    ]

    with pytest.raises(BenchError, match="not running"):
        manager.stop()

    wizard = _listen(config.admin.port, *command, root, "--wizard", **{WIZARD_VARIABLE: root})
    manager.stop()
    assert wizard.wait(timeout=5) == -signal.SIGTERM
    assert [other.poll() for other in others] == [None] * len(others)
    for other in others:
        other.kill()
        other.wait()


def test_a_command_line_that_is_not_text_does_not_hide_the_others(tmp_path: Path, monkeypatch) -> None:
    ps = tmp_path / "ps"
    ps.write_text("#!/bin/sh\nprintf '  41 other \\377\\n  42 find-me\\nfind-me on a second line\\n'\n")
    ps.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)

    assert find_pids("find-me") == {42}


def test_a_reload_does_not_replace_a_process_that_cannot_be_stopped(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    process = _leftover(manager, "web")
    manager._procs["web"] = process
    record = (manager.bench.pids_path / "web.pid").read_text()
    manager.reload_request_file.write_text("web")
    monkeypatch.setattr("pilot.managers.processes.local.stop_groups", lambda groups, *_, **__: list(groups))

    manager._apply_reload_request({"web": _definition("web")})

    assert manager._procs["web"] is process
    assert (manager.bench.pids_path / "web.pid").read_text() == record
    process.kill()
    process.wait()


def test_a_group_member_that_outlives_its_leader_is_killed() -> None:
    script = "(trap '' TERM; echo ready; while :; do sleep 0.1; done) & wait"
    leader = subprocess.Popen(["sh", "-c", script], stdout=subprocess.PIPE, start_new_session=True)
    assert leader.stdout is not None
    leader.stdout.readline()

    stop_groups([leader.pid], 0.5, reap=leader.poll)

    assert leader.returncode == -signal.SIGTERM
    command = ["ps", "-A", "-o", "pgid=", "-o", "stat="]
    rows = [line.split() for line in subprocess.check_output(command, text=True).splitlines()]
    # An orphan that was killed stays in the group as a zombie until init reaps it.
    assert all(state.startswith("Z") for group, state in rows if int(group) == leader.pid)


def test_a_refused_signal_does_not_end_the_wait_for_a_group(monkeypatch) -> None:
    """macOS refuses to signal a group whose last process is exiting."""
    process = subprocess.Popen(["sleep", "0.5"], start_new_session=True)

    def refuse(group: int, number: int) -> None:
        raise PermissionError

    monkeypatch.setattr("pilot.managers.processes.spawned.os.killpg", refuse)

    assert stop_groups([process.pid], 5, reap=process.poll) == []
    assert process.returncode == 0


def test_a_stop_while_processes_start_is_not_a_crash(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    spawn = manager._spawn

    def spawn_and_stop(definition: ProcessDefinition) -> None:
        spawn(definition)
        os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(manager, "_spawn", spawn_and_stop)
    sleeping = [
        ProcessDefinition(name=name, argv=["sleep", "30"], log_file=Path("/dev/null"))
        for name in ("web", "x")
    ]

    manager._run_processes(sleeping)

    assert list(manager._procs) == ["web"]
    assert manager._procs["web"].returncode == -signal.SIGTERM


def test_a_stop_while_exits_are_checked_is_not_a_crash(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    reap = manager._reap_exited

    def stop_and_reap(is_critical: dict[str, bool]) -> str | None:
        os.kill(os.getpid(), signal.SIGTERM)
        return reap(is_critical)

    monkeypatch.setattr(manager, "_reap_exited", stop_and_reap)

    manager._run_processes([ProcessDefinition(name="web", argv=["sleep", "30"], log_file=Path("/dev/null"))])

    assert manager._procs["web"].returncode == -signal.SIGTERM


@pytest.mark.parametrize(
    ("value", "seconds"), [("00:07", 7), ("02:03", 123), ("01:02:03", 3723), ("2-01:02:03", 176523)]
)
def test_elapsed_time_of_ps_is_read(value: str, seconds: int) -> None:
    assert parse_elapsed_time(value) == seconds


def test_a_file_of_an_older_pilot_counts_only_for_an_older_process(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    process = subprocess.Popen(["sleep", "60"])
    manager.pid_file.write_text(str(process.pid))
    assert manager.is_running() is True
    with pytest.raises(BenchError, match="older Pilot"):
        manager.stop()
    assert process.poll() is None

    # The process started after the file was written, so it reused the pid.
    os.utime(manager.pid_file, (time.time() - 60, time.time() - 60))
    assert manager.is_running() is False
    process.kill()
    process.wait()


def test_a_start_keeps_the_record_of_a_leftover_it_cannot_identify(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    monkeypatch.setattr(manager, "write_config", lambda: None)
    monkeypatch.setattr(manager.bench, "write_common_site_config", lambda: None)
    web = ProcessDefinition(name="web", argv=["true"], log_file=Path("/dev/null"))
    monkeypatch.setattr(manager, "_process_definitions", lambda: [web])
    leftover = subprocess.Popen(["sleep", "60"], start_new_session=True)
    pid_file = manager.bench.pids_path / "web.pid"
    pid_file.write_text(str(leftover.pid))

    with pytest.raises(BenchError, match=f"kill -9 -- -{leftover.pid}"):
        manager.start()

    assert pid_file.read_text() == str(leftover.pid)
    assert leftover.poll() is None
    leftover.kill()
    leftover.wait()


def test_the_group_of_an_older_pilot_is_kept_after_its_leader_ended(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    leader = subprocess.Popen(
        ["sh", "-c", "sleep 60 & echo $!"], stdout=subprocess.PIPE, start_new_session=True
    )
    assert leader.stdout is not None
    member = int(leader.stdout.readline())
    leader.wait()
    pid_file = manager.bench.pids_path / "web.pid"
    pid_file.write_text(str(leader.pid))

    with pytest.raises(BenchError, match="could not stop it"):
        manager.stop_orphans()
    assert pid_file.exists()

    os.kill(member, signal.SIGKILL)
    _wait_until_gone(member)
    manager.stop_orphans()
    assert not pid_file.exists()


def _wait_until_gone(pid: int) -> None:
    deadline = time.monotonic() + 5
    while (state := read_ps(pid, "stat")) and not state.startswith("Z"):
        assert time.monotonic() < deadline
        time.sleep(0.05)


def test_a_leftover_that_sigkill_does_not_end_keeps_its_record(tmp_path: Path, monkeypatch) -> None:
    """A process in uninterruptible I/O outlives SIGKILL."""
    manager = _manager(tmp_path, monkeypatch)
    process = _leftover(manager, "web")
    monkeypatch.setattr("pilot.managers.processes.local.stop_groups", lambda groups, *_: list(groups))

    for stop in (manager.clear_leftovers, manager.stop_orphans, manager.stop):
        with pytest.raises(BenchError, match="could not stop it"):
            stop()

    assert (manager.bench.pids_path / "web.pid").exists()
    process.kill()
    process.wait()


def test_stop_groups_names_the_groups_that_did_not_end(monkeypatch) -> None:
    monkeypatch.setattr("pilot.managers.processes.spawned.signal_group", lambda group, number: True)
    monkeypatch.setattr("pilot.managers.processes.spawned.is_group_running", lambda group: group == 7)

    assert stop_groups([6, 7], 0.1) == [7]


def test_a_group_counts_as_running_when_it_cannot_be_listed(tmp_path: Path, monkeypatch) -> None:
    process = subprocess.Popen(["sleep", "60"], start_new_session=True)
    ps = tmp_path / "ps"
    ps.write_text("#!/bin/sh\nexit 1\n")
    ps.chmod(0o755)
    with monkeypatch.context() as patch:
        patch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
        assert is_group_running(process.pid) is True
    process.kill()
    process.wait()
    assert is_group_running(process.pid) is False


def test_the_macos_environment_leaves_out_the_arguments() -> None:
    information = (
        struct.pack("=i", 3)
        + b"/usr/bin/python\0\0\0\0\0"
        + b"python\0\0BENCH=/argument\0"
        + b"PATH=/bin\0BENCH=/environment\0\0ptr_munge=1\0"
    )

    assert parse_process_arguments(information) == [b"PATH=/bin", b"BENCH=/environment"]
    assert parse_process_arguments(b"") == []


def test_a_deleted_bench_cannot_be_claimed(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    monkeypatch.setattr(manager.bench, "path", tmp_path / "gone")

    with pytest.raises(BenchError, match="was deleted"), manager.claim(0):
        pass


def test_the_macos_start_has_microseconds(monkeypatch) -> None:
    def fill(pid: int, flavor: int, argument: object, buffer: ctypes.Array, size: int) -> int:
        struct.pack_into("=QQ", buffer, size - 16, 1700000000, 42)
        return size if pid == 5 else 0

    monkeypatch.setattr("pilot.managers.processes.spawned.sys.platform", "darwin")
    monkeypatch.setattr(ctypes, "CDLL", lambda _: SimpleNamespace(proc_pidinfo=fill))

    assert read_start(5) == "1700000000.000042"
    assert read_start(6) == ""


def test_an_unreaped_leader_does_not_hide_its_group(tmp_path: Path, monkeypatch) -> None:
    """A container without an init process never reaps a leftover leader."""
    manager = _manager(tmp_path, monkeypatch)
    monkeypatch.setattr(manager, "stop_grace_seconds", 0.2)
    leader = subprocess.Popen(
        ["sh", "-c", "sleep 60 & echo $!"], stdout=subprocess.PIPE, start_new_session=True
    )
    PidFile(manager.bench.pids_path / "web.pid").write(leader.pid)
    assert leader.stdout is not None
    member = int(leader.stdout.readline())
    os.waitid(os.P_PID, leader.pid, os.WEXITED | os.WNOWAIT)

    assert manager.stop_orphans() is True

    state = read_ps(member, "stat")
    assert not state or state.startswith("Z")
    leader.wait()


@pytest.mark.parametrize("is_ours", [True, False])
def test_a_leftover_group_without_its_leader_needs_the_marker(
    tmp_path: Path, monkeypatch, is_ours: bool
) -> None:
    manager = _manager(tmp_path, monkeypatch)
    root = str(manager.bench.path) if is_ours else "/elsewhere"
    # macOS hides the environment of its own programs, such as sleep.
    script = '"$0" -c "import time; time.sleep(60)" & echo $!; read line'
    leader = subprocess.Popen(
        ["sh", "-c", script, sys.executable],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
        env={**os.environ, RUNNER_VARIABLE: root},
    )
    assert leader.stdout is not None
    member = int(leader.stdout.readline())
    PidFile(manager.bench.pids_path / "web.pid").write(leader.pid)
    assert leader.stdin is not None
    leader.stdin.close()
    leader.wait(timeout=5)

    if is_ours:
        assert manager.stop_orphans() is True
    else:
        with pytest.raises(BenchError, match="could not stop it"):
            manager.stop_orphans()

    # An unproven leftover is reported again next time.
    assert (manager.bench.pids_path / "web.pid").exists() is not is_ours
    state = read_ps(member, "stat")
    assert (not state or state.startswith("Z")) is is_ours
    if not is_ours:
        os.kill(member, signal.SIGKILL)


def test_spawned_processes_carry_the_marker(tmp_path: Path, monkeypatch) -> None:
    manager = _manager(tmp_path, monkeypatch)
    output = tmp_path / "bench"
    argv = ["sh", "-c", f'printf %s "${RUNNER_VARIABLE}" > "$0"', str(output)]
    manager._spawn(ProcessDefinition(name="probe", argv=argv, log_file=Path("/dev/null")))

    manager._procs["probe"].wait(timeout=5)

    assert output.read_text() == str(manager.bench.path)


def test_each_ps_field_has_its_own_option(monkeypatch) -> None:
    """BSD ps reads `-o stat=,etime=` as one field with a header."""
    commands: list[list[str]] = []

    def run(command: list[str], **_: object) -> subprocess.CompletedProcess:
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "S 00:01\n", "")

    monkeypatch.setattr("pilot.managers.processes.spawned.subprocess.run", run)

    read_ps(1, "stat", "etime")

    assert commands[0][2:6] == ["-o", "stat=", "-o", "etime="]
