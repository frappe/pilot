from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest

from pilot.internal.tasks.process_identity import (
    ProcessIdentity,
    ProcessInspector,
    ProcessOwnership,
    _DarwinPsBackend,
)


@pytest.fixture
def owned_process():
    launch_id = "test-launch-id"
    argv = [sys.executable, "-c", "import time; time.sleep(60)"]
    process = subprocess.Popen(
        argv,
        start_new_session=True,
        env={**os.environ, "BENCH_TASK_LAUNCH_ID": launch_id},
    )
    try:
        yield process, argv, launch_id
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)


def test_process_identity_round_trips_owned_group(owned_process) -> None:
    process, argv, launch_id = owned_process
    inspector = ProcessInspector()

    identity = inspector.capture(process.pid, argv, launch_id)

    assert inspector.inspect(identity, argv) == ProcessOwnership.OWNED
    assert type(identity).from_dict(identity.to_dict()) == identity


def test_capture_waits_for_child_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    inspector = ProcessInspector()
    argv = [sys.executable, "-c", "pass"]
    expected_hash = inspector._argv_hash(argv)
    snapshots = iter(
        [
            SimpleNamespace(
                state="R",
                pgid=123,
                sid=123,
                start_ticks=1,
                uid=os.getuid(),
                argv_hash="pre-exec-command",
            ),
            SimpleNamespace(
                state="R",
                pgid=123,
                sid=123,
                start_ticks=1,
                uid=os.getuid(),
                argv_hash=expected_hash,
            ),
        ]
    )
    monkeypatch.setattr(inspector, "_read_process", lambda pid: next(snapshots))
    monkeypatch.setattr(inspector, "_has_launch_id", lambda pid, launch_id: True)
    monkeypatch.setattr(inspector, "_read_boot_id", lambda: "boot")
    monkeypatch.setattr("pilot.internal.tasks.process_identity.time.sleep", lambda _: None)

    identity = inspector.capture(123, argv, "launch")

    assert identity.argv_hash == expected_hash


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("boot_id", "another-boot"),
        ("start_ticks", -1),
        ("uid", -1),
        ("pgid", -1),
        ("sid", -1),
        ("argv_hash", "wrong"),
        ("launch_id", "wrong"),
    ],
)
def test_process_identity_rejects_mismatched_ownership(
    owned_process,
    field: str,
    value,
) -> None:
    process, argv, launch_id = owned_process
    inspector = ProcessInspector()
    identity = replace(inspector.capture(process.pid, argv, launch_id), **{field: value})

    assert inspector.inspect(identity, argv) == ProcessOwnership.STALE


def test_missing_process_identity_is_dead() -> None:
    argv = [sys.executable, "-c", "input()"]
    inspector = ProcessInspector()
    process = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        start_new_session=True,
        env={**os.environ, "BENCH_TASK_LAUNCH_ID": "gone"},
    )
    identity = inspector.capture(process.pid, argv, "gone")
    process.communicate(b"\n", timeout=5)

    assert inspector.inspect(identity, argv) == ProcessOwnership.DEAD


def test_live_descendant_keeps_owned_group_after_leader_exits() -> None:
    launch_id = "orphan-launch"
    argv = [
        sys.executable,
        "-c",
        "import subprocess,sys,time; "
        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
        "time.sleep(0.2)",
    ]
    leader = subprocess.Popen(
        argv,
        start_new_session=True,
        env={**os.environ, "BENCH_TASK_LAUNCH_ID": launch_id},
    )
    inspector = ProcessInspector()
    identity = inspector.capture(leader.pid, argv, launch_id)

    try:
        leader.wait(timeout=5)
        assert inspector.inspect(identity, argv) == ProcessOwnership.OWNED
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(identity.pgid, signal.SIGKILL)


def test_permission_failure_is_unknown(
    owned_process,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process, argv, launch_id = owned_process
    inspector = ProcessInspector()
    identity = inspector.capture(process.pid, argv, launch_id)
    monkeypatch.setattr(inspector, "_read_process", lambda pid: (_ for _ in ()).throw(PermissionError()))

    assert inspector.inspect(identity, argv) == ProcessOwnership.UNKNOWN


def test_different_expected_arguments_are_stale(owned_process) -> None:
    process, argv, launch_id = owned_process
    inspector = ProcessInspector()
    identity = inspector.capture(process.pid, argv, launch_id)

    assert inspector.inspect(identity, [*argv, "other"]) == ProcessOwnership.STALE


class FakePs:
    """Answers the ps and sysctl calls of the macOS backend from a process table of
    pid -> (group, state, user, command, environment), and counts them."""

    def __init__(self, table: dict[int, tuple[int, str, int, str, str]]) -> None:
        self.table = table
        self.calls = 0

    def run(self, argv: list[str], **_: object) -> subprocess.CompletedProcess:
        self.calls += 1
        if argv[0] == "sysctl":
            return subprocess.CompletedProcess(argv, 0, "boot\n", "")
        pids = list(self.table) if "-A" in argv else [int(argv[argv.index("-p") + 1])]
        rows = [self.render(pid, argv) for pid in pids if pid in self.table]
        return subprocess.CompletedProcess(argv, 0 if rows else 1, "".join(f"{row}\n" for row in rows), "")

    def render(self, pid: int, argv: list[str]) -> str:
        group, state, user, command, environment = self.table[pid]
        shown = f"{command} {environment}" if "-E" in argv else command
        if "-A" in argv:
            return f"{pid:>5} {group:>5} {shown}" if "pgid=" in argv else f"{pid:>5}"
        return shown if argv[-1] == "command=" else f"{pid} 1 {group} {state} {user} 10:00AM"


@pytest.fixture
def macos_host(monkeypatch: pytest.MonkeyPatch) -> FakePs:
    """A Mac with 300 unrelated processes."""
    host = FakePs({pid: (pid, "S", os.getuid(), "/usr/bin/other --flag", "A=1") for pid in range(1000, 1300)})
    monkeypatch.setattr("pilot.internal.tasks.process_identity.subprocess.run", host.run)
    monkeypatch.setattr("pilot.internal.tasks.process_identity.os.getsid", lambda pid: pid)
    return host


def _macos_identity() -> ProcessIdentity:
    return ProcessIdentity(
        pid=50,
        pgid=50,
        sid=50,
        boot_id="boot",
        start_ticks=1,
        uid=os.getuid(),
        argv_hash=_DarwinPsBackend().argv_hash(["python", "task"]),
        launch_id="ours",
    )


def test_macos_finds_owned_processes_without_a_ps_for_each_process(macos_host: FakePs) -> None:
    user, entry = os.getuid(), "BENCH_TASK_LAUNCH_ID=ours"
    macos_host.table |= {
        51: (50, "S", user, "python child", entry),
        # Detached from the group, and still ours.
        52: (52, "S", user, "python detached", f"A=1 {entry} B=2"),
        53: (50, "Z", user, "python zombie", entry),
        54: (54, "S", user + 1, "python other-user", entry),
        55: (55, "S", user, "python other-task", "BENCH_TASK_LAUNCH_ID=theirs"),
    }

    assert ProcessInspector(_DarwinPsBackend()).owned_pids(_macos_identity()) == {51, 52}
    assert macos_host.calls < 20


@pytest.mark.parametrize(
    ("members", "ownership"),
    [
        ({}, ProcessOwnership.DEAD),
        ({52: (52, "BENCH_TASK_LAUNCH_ID=ours")}, ProcessOwnership.OWNED),
        # Without the launch id, a group member may still be the task's.
        ({51: (50, "A=1")}, ProcessOwnership.UNKNOWN),
    ],
)
def test_macos_inspects_a_group_without_its_leader(macos_host: FakePs, members, ownership) -> None:
    for pid, (group, environment) in members.items():
        macos_host.table[pid] = (group, "S", os.getuid(), "python child", environment)

    inspector = ProcessInspector(_DarwinPsBackend())

    assert inspector.inspect(_macos_identity(), ["python", "task"]) == ownership
    assert macos_host.calls < 20


def test_macos_finds_a_wrapper_by_its_command_line(macos_host: FakePs) -> None:
    macos_host.table[60] = (60, "S", os.getuid(), "python -m wrapper /tasks/one", "")
    inspector = ProcessInspector(_DarwinPsBackend())

    assert inspector.get_pid_matching(["wrapper", "/tasks/one"]) == 60
    assert inspector.get_pid_matching(["wrapper", "/tasks/two"]) is None
    assert macos_host.calls < 20


def test_macos_reads_past_a_command_that_is_not_text(macos_host: FakePs, monkeypatch) -> None:
    macos_host.table[51] = (50, "S", os.getuid(), "python child", "BENCH_TASK_LAUNCH_ID=ours")
    run = macos_host.run

    def run_with_bytes(argv: list[str], **options: object) -> subprocess.CompletedProcess:
        b"\xff".decode(errors=str(options.get("errors") or "strict"))
        return run(argv, **options)

    monkeypatch.setattr("pilot.internal.tasks.process_identity.subprocess.run", run_with_bytes)

    assert ProcessInspector(_DarwinPsBackend()).owned_pids(_macos_identity()) == {51}


def test_macos_reports_a_failed_listing_as_unknown(macos_host: FakePs) -> None:
    macos_host.table.clear()

    inspector = ProcessInspector(_DarwinPsBackend())

    assert inspector.inspect(_macos_identity(), ["python", "task"]) == ProcessOwnership.UNKNOWN
    with pytest.raises(OSError):
        inspector.get_pid_matching(["wrapper"])


def test_macos_reports_an_environment_it_cannot_read_as_unknown(macos_host: FakePs, monkeypatch) -> None:
    macos_host.table[51] = (50, "S", os.getuid(), "python child", "BENCH_TASK_LAUNCH_ID=ours")
    run = macos_host.run

    def fail_to_read_environment(argv: list[str], **options: object) -> subprocess.CompletedProcess:
        if "-E" in argv and "-p" in argv:
            return subprocess.CompletedProcess(argv, 1, "", "")
        return run(argv, **options)

    monkeypatch.setattr("pilot.internal.tasks.process_identity.subprocess.run", fail_to_read_environment)

    inspector = ProcessInspector(_DarwinPsBackend())

    assert inspector.inspect(_macos_identity(), ["python", "task"]) == ProcessOwnership.UNKNOWN


@pytest.mark.parametrize(
    ("leader_environment", "ownership"),
    [("BENCH_TASK_LAUNCH_ID=ours", ProcessOwnership.OWNED), (None, ProcessOwnership.UNKNOWN)],
)
def test_macos_counts_a_group_member_whose_environment_is_hidden(
    macos_host: FakePs, monkeypatch, leader_environment, ownership
) -> None:
    """macOS shows no environment for its own programs, such as git."""

    def getpgid(pid: int) -> int:
        if pid not in macos_host.table:
            raise ProcessLookupError(pid)
        return macos_host.table[pid][0]

    monkeypatch.setattr("pilot.internal.tasks.process_identity.os.getpgid", getpgid)
    user = os.getuid()
    macos_host.table |= {51: (50, "S", user, "git fetch", ""), 52: (52, "S", user, "git other", "")}
    if leader_environment:
        macos_host.table[50] = (50, "S", user, "python task", leader_environment)

    members = ProcessInspector(_DarwinPsBackend()).inspect_members(_macos_identity())

    assert members.pop(51) == ownership
    assert members == ({50: ProcessOwnership.OWNED} if leader_environment else {})
