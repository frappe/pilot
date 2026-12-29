"""Tests for pilot.tasks - TaskRunner and TaskReader."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

import pilot.internal.tasks.runner as task_runner_module
import pilot.managers.task.reader as task_reader_module
from pilot.internal.streams import Pause
from pilot.internal.tasks.runner import UNLISTED_TASK_RETENTION_LIMIT
from pilot.internal.tasks.store import TaskStore
from pilot.managers.task.models import TaskStatus
from pilot.managers.task.reader import TaskReader, collapse_cr
from pilot.tasks import TaskRunner


def test_generate_task_id_format() -> None:
    task_id = task_runner_module.generate_task_id()
    assert re.match(r"^\d{8}-\d{6}-[a-f0-9]{6}$", task_id), f"Unexpected format: {task_id!r}"


def task_argv(tmp_path: Path, command: str, args: dict) -> list[str]:
    task_id = TaskRunner(tmp_path).run(command, args)
    meta = json.loads((tmp_path / "tasks" / task_id / "meta.json").read_text())
    return meta["command_argv"]


def test_command_argv_migrate(tmp_path: Path) -> None:
    argv = task_argv(tmp_path, "migrate", {"operation_id": "op123", "site": "mysite.localhost"})
    assert argv[0] == sys.executable
    assert argv[1:3] == ["-m", "pilot.tasks.migrate"]
    assert str(tmp_path) in argv
    assert "mysite.localhost" in argv


def test_command_argv_clear_cache(tmp_path: Path) -> None:
    argv = task_argv(tmp_path, "clear-cache", {"site": "mysite.localhost"})
    assert argv[0] == sys.executable
    assert argv[1:3] == ["-m", "pilot.tasks.clear_cache"]
    assert str(tmp_path) in argv
    assert "mysite.localhost" in argv


def test_command_argv_setup_letsencrypt_carries_site_and_email(tmp_path: Path) -> None:
    argv = task_argv(
        tmp_path,
        "setup-letsencrypt",
        {"site": "mysite.localhost", "email": "ops@example.com"},
    )

    assert argv[1:3] == ["-m", "pilot.tasks.setup_letsencrypt"]
    assert argv[-4:] == ["--site", "mysite.localhost", "--email", "ops@example.com"]


def test_command_argv_install_app(tmp_path: Path) -> None:
    argv = task_argv(tmp_path, "install-app", {"site": "mysite.localhost", "app": "erpnext"})
    # install-app uses the install_app_task module (chains install + build)
    assert argv[0] == sys.executable
    assert argv[1:3] == ["-m", "pilot.tasks.install_app"]
    assert str(tmp_path) in argv
    assert "mysite.localhost" in argv
    assert "erpnext" in argv


def test_command_argv_uninstall_app(tmp_path: Path) -> None:
    argv = task_argv(
        tmp_path,
        "uninstall-app",
        {"site": "mysite.localhost", "app": "erpnext"},
    )
    assert argv[0] == sys.executable
    assert argv[1:3] == ["-m", "pilot.tasks.uninstall_app"]
    assert str(tmp_path) in argv
    assert "mysite.localhost" in argv
    assert "erpnext" in argv


def test_command_argv_new_site_carries_no_db_type(tmp_path: Path) -> None:
    # The engine is a bench-level setting now, so site tasks never pass --db-type.
    argv = task_argv(tmp_path, "new-site", {"name": "site1.localhost", "admin_password": "x"})
    assert argv[1:3] == ["-m", "pilot.tasks.new_site"]
    assert "site1.localhost" in argv
    assert "--db-type" not in argv


@pytest.mark.parametrize(
    "command,args",
    [
        ("new-site", {"name": "site.localhost"}),
        ("new-site-from-backup", {"name": "site.localhost", "db_file": "/tmp/db.sql"}),
        ("reinstall-site", {"site": "site.localhost"}),
    ],
)
def test_site_tasks_require_admin_password(tmp_path: Path, command: str, args: dict) -> None:
    with pytest.raises(ValueError, match="admin_password"):
        TaskRunner(tmp_path).run(command, args)


@pytest.mark.parametrize("password", ["", "   ", None])
def test_site_tasks_reject_empty_admin_password(tmp_path: Path, password) -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        TaskRunner(tmp_path).run("new-site", {"name": "site.localhost", "admin_password": password})


@pytest.mark.parametrize("blank", ["name", "description", "publisher", "email"])
def test_new_app_rejects_blank_required_args(tmp_path: Path, blank: str) -> None:
    args = {"name": "people", "description": "Hi", "publisher": "Frappe", "email": "t@f.io"}
    args[blank] = "  "
    with pytest.raises(ValueError, match="must not be empty"):
        TaskRunner(tmp_path).run("new-app", args)


def test_command_argv_get_app(tmp_path: Path) -> None:
    argv = task_argv(tmp_path, "get-app", {"name": "erpnext", "repo": "https://github.com/frappe/erpnext"})
    assert argv[0] == sys.executable
    assert argv[1:3] == ["-m", "pilot.tasks.get_app"]
    assert str(tmp_path) in argv
    assert "https://github.com/frappe/erpnext" in argv


def test_command_argv_get_app_with_branch(tmp_path: Path) -> None:
    argv = task_argv(
        tmp_path,
        "get-app",
        {"name": "erpnext", "repo": "https://github.com/frappe/erpnext", "branch": "version-16"},
    )
    assert "--branch" in argv
    assert "version-16" in argv


def test_command_argv_get_and_install_app_accepts_site_alias(tmp_path: Path) -> None:
    argv = task_argv(
        tmp_path,
        "get-and-install-app",
        {
            "site": "mysite.localhost",
            "repo": "https://github.com/frappe/helpdesk",
        },
    )

    assert argv[1:3] == ["-m", "pilot.tasks.get_and_install_app"]
    assert "--site" in argv
    assert "mysite.localhost" in argv
    assert "--sites" not in argv


def test_command_argv_rejects_credentials_in_repo_url(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Git provider connection"):
        TaskRunner(tmp_path).run(
            "get-app",
            {"name": "private", "repo": "https://token@github.com/acme/private.git"},
        )


def test_command_argv_build_no_app(tmp_path: Path) -> None:
    argv = task_argv(tmp_path, "build", {})
    assert argv[0] == sys.executable
    assert argv[1:3] == ["-m", "pilot.tasks.build"]
    assert str(tmp_path) in argv
    assert "--app" not in argv


def test_command_argv_build_with_app(tmp_path: Path) -> None:
    argv = task_argv(tmp_path, "build", {"app": "erpnext"})
    assert argv[0] == sys.executable
    assert argv[1:3] == ["-m", "pilot.tasks.build"]
    assert "--app" in argv
    assert "erpnext" in argv


def test_command_argv_update(tmp_path: Path) -> None:
    argv = task_argv(tmp_path, "update", {"operation_id": "op123"})
    assert argv[0] == sys.executable
    assert argv[1:3] == ["-m", "pilot.tasks.update"]
    assert str(tmp_path) in argv


def test_command_argv_switch_branch(tmp_path: Path) -> None:
    argv = task_argv(tmp_path, "switch-branch", {"name": "gameplan", "branch": "develop"})
    assert argv[0] == sys.executable
    assert argv[1:3] == ["-m", "pilot.tasks.switch_branch"]
    assert str(tmp_path) in argv
    assert "gameplan" in argv
    assert "develop" in argv


def test_command_argv_backup_site(tmp_path: Path) -> None:
    argv = task_argv(tmp_path, "backup-site", {"site": "mysite.localhost"})
    assert argv[0] == sys.executable
    assert argv[1:3] == ["-m", "pilot.tasks.backup_site"]
    assert str(tmp_path) in argv
    assert "mysite.localhost" in argv
    assert "--with-files" not in argv


def test_command_argv_unknown_command_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Unknown command"):
        TaskRunner(tmp_path).run("hack-the-system", {})


def test_command_argv_missing_site_raises(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="site"):
        TaskRunner(tmp_path).run("migrate", {"operation_id": "op123"})


def test_command_argv_install_app_requires_app(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="app"):
        TaskRunner(tmp_path).run("install-app", {"site": "mysite.localhost"})


def test_command_argv_switch_branch_requires_name_and_branch(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="name"):
        TaskRunner(tmp_path).run("switch-branch", {"branch": "develop"})
    with pytest.raises(ValueError, match="branch"):
        TaskRunner(tmp_path).run("switch-branch", {"name": "gameplan"})


def _make_task_dir(
    tasks_root: Path,
    task_id: str,
    status: str = "success",
    command: str = "build",
    started_at: str = "2026-05-21T14:30:22+00:00",
) -> Path:
    """Helper: create a minimal on-disk task directory."""
    task_dir = tasks_root / task_id
    task_dir.mkdir(parents=True)
    meta = {
        "task_id": task_id,
        "command": command,
        "args": {},
        "command_argv": ["/usr/bin/bench", "frappe", "build"],
        "started_at": started_at,
        "finished_at": "2026-05-21T14:30:35+00:00",
        "exit_code": 0,
    }
    (task_dir / "meta.json").write_text(json.dumps(meta))
    (task_dir / "status").write_text(status)
    (task_dir / "pid").write_text("12345")
    (task_dir / "output.log").write_text("")
    return task_dir


def test_read_output_returns_last_n_lines(tmp_path: Path) -> None:
    task_id = "20260521-143022-aabbcc"
    task_dir = _make_task_dir(tmp_path / "tasks", task_id)
    lines = [f"line {i}" for i in range(1, 301)]
    (task_dir / "output.log").write_text("\n".join(lines))

    reader = TaskReader(tmp_path)
    with patch("os.kill", return_value=None):
        result = reader.read_output(task_id, lines=50)

    assert len(result) == 50
    assert result[0] == "line 251"
    assert result[-1] == "line 300"


def test_read_output_returns_all_lines_when_fewer_than_limit(tmp_path: Path) -> None:
    task_id = "20260521-143022-aabbcc"
    task_dir = _make_task_dir(tmp_path / "tasks", task_id)
    (task_dir / "output.log").write_text("alpha\nbeta\ngamma")

    reader = TaskReader(tmp_path)
    with patch("os.kill", return_value=None):
        result = reader.read_output(task_id, lines=200)

    assert result == ["alpha", "beta", "gamma"]


def test_get_progress_reads_steps_and_the_running_step_progress_bar(tmp_path: Path) -> None:
    task_id = "20260521-143022-aabbcc"
    task_dir = _make_task_dir(tmp_path / "tasks", task_id, status="running")
    (task_dir / "output.log").write_text(
        "STEP fetch,100.5 Fetch erpnext\ncloning\nSTEP install,160.0,lucide-package-plus Install erpnext on site1\n"
        "Updating DocTypes for erpnext : [====      ] 45%\n"
    )
    reader = TaskReader(tmp_path)

    progress = reader.get_progress(reader.read_task(task_id))

    assert progress == {
        "steps": [
            {"key": "fetch", "label": "Fetch erpnext", "icon": None, "status": "done", "started_at": 100.5},
            {
                "key": "install",
                "label": "Install erpnext on site1",
                "icon": "lucide-package-plus",
                "status": "running",
                "started_at": 160.0,
            },
        ],
        "activity": "Updating DocTypes for erpnext",
        "percent": 45,
        "error": None,
    }


def test_get_progress_reads_a_partial_last_line(tmp_path: Path) -> None:
    task_id = "20260521-143022-aabbcc"
    task_dir = _make_task_dir(tmp_path / "tasks", task_id, status="running")
    (task_dir / "output.log").write_text("STEP fetch,100.5 Fetch\nworking 10%")

    progress = TaskReader(tmp_path).get_progress(TaskReader(tmp_path).read_task(task_id))

    assert progress["steps"][0]["key"] == "fetch"
    assert progress["percent"] == 10


def test_read_output_tail_spans_blocks_beyond_the_first_read(tmp_path: Path) -> None:
    envelope = "<14>1 2026-07-15T12:00:00Z host build 1 - - "
    task_id = "20260521-143022-aabbcc"
    task_dir = _make_task_dir(tmp_path / "tasks", task_id)
    lines = [f"{envelope}líne {i} é" for i in range(3000)]
    lines.append("")  # interior blank line
    lines.append(f"{envelope}[10%]\r{envelope}[20%]")
    lines.append(f"{envelope}{'x' * 70000}")
    lines += [envelope] * 3000
    (task_dir / "output.log").write_text("\n".join(lines) + "\n\n")

    reader = TaskReader(tmp_path)
    full = reader.read_output(task_id)

    assert reader.read_output(task_id, lines=5) == full[-5:]
    assert reader.read_output(task_id, lines=5)[-2] == "[20%]"
    assert reader.read_output(task_id, lines=3005) == full[-3005:]
    assert full[0] == "líne 0 é"


def test_read_task_skips_the_queue_scan_unless_queued(tmp_path: Path) -> None:
    task_id = "20260521-143022-aabbcc"
    _make_task_dir(tmp_path / "tasks", task_id, status="running")
    reader = TaskReader(tmp_path)

    with patch.object(reader._queue, "positions", return_value={task_id: 3}) as positions:
        assert reader.read_task(task_id).queue_position is None
        assert positions.call_count == 0
        (tmp_path / "tasks" / task_id / "status").write_text("queued")
        assert reader.read_task(task_id).queue_position == 3
        assert positions.call_count == 1


def test_get_progress_ignores_step_text_inside_ordinary_lines(tmp_path: Path) -> None:
    envelope = "<14>1 2026-07-15T12:00:00Z host build 1 - - "
    task_id = "20260521-143022-aabbcc"
    task_dir = _make_task_dir(tmp_path / "tasks", task_id, status="running")
    (task_dir / "output.log").write_text(
        "xSTEP fake,1.0 Fake\n"
        f"{envelope}STEP real,2.0,icon Real\n"
        "notes about STEP-FAILED things\n"
        "foo\rSTEP crstep,3.0 CR Step\n"
        "STEP bar,4.0 Bar\rworking 20%\n"
    )
    reader = TaskReader(tmp_path)

    progress = reader.get_progress(reader.read_task(task_id))

    assert [step["key"] for step in progress["steps"]] == ["real", "crstep"]
    assert progress["steps"][0]["status"] == "done"
    assert progress["activity"] == "working"
    assert progress["percent"] == 20


def test_get_progress_step_done_clears_the_running_activity(tmp_path: Path) -> None:
    task_id = "20260521-143022-aabbcc"
    task_dir = _make_task_dir(tmp_path / "tasks", task_id, status="running")
    (task_dir / "output.log").write_text("STEP fetch,1.0 Fetch\nworking 10%\nSTEP done,2.0\n")
    reader = TaskReader(tmp_path)

    progress = reader.get_progress(reader.read_task(task_id))

    assert [step["status"] for step in progress["steps"]] == ["done"]
    assert progress["activity"] is None
    assert progress["percent"] is None

    (task_dir / "output.log").write_text("STEP fetch,1.0 Fetch\nworking 10%\nSTEP install,2.0 Install\n")
    progress = reader.get_progress(reader.read_task(task_id))
    assert [step["status"] for step in progress["steps"]] == ["done", "running"]
    assert progress["activity"] is None
    assert progress["percent"] is None


def test_get_progress_without_an_output_log(tmp_path: Path) -> None:
    task_id = "20260521-143022-aabbcc"
    task_dir = _make_task_dir(tmp_path / "tasks", task_id, status="failed")
    (task_dir / "output.log").unlink()
    reader = TaskReader(tmp_path)

    progress = reader.get_progress(reader.read_task(task_id))

    assert progress == {"steps": [], "activity": None, "percent": None, "error": ""}


def test_get_progress_marks_the_failed_step_and_keeps_the_last_error_line(tmp_path: Path) -> None:
    task_id = "20260521-143022-aabbcc"
    task_dir = _make_task_dir(tmp_path / "tasks", task_id, status="failed")
    (task_dir / "output.log").write_text(
        "STEP fetch,100.5 Fetch erpnext\nError: could not fetch payments\nSTEP-FAILED fetch,101.0\n"
    )
    reader = TaskReader(tmp_path)

    progress = reader.get_progress(reader.read_task(task_id))

    assert [step["status"] for step in progress["steps"]] == ["failed"]
    assert progress["error"] == "Error: could not fetch payments"


def test_iter_output_streams_display_text_without_syslog_envelopes(tmp_path: Path) -> None:
    task_id = "20260521-143022-aabbcc"
    task_dir = _make_task_dir(tmp_path / "tasks", task_id)
    envelope = "<14>1 2026-07-15T12:00:00Z host build 1 - - "
    (task_dir / "output.log").write_text(f"{envelope}started\n{envelope}[50%]\r{envelope}[70%]\n")

    output = "".join(TaskReader(tmp_path).iter_output(task_id))

    assert output == "started\n[70%]\n"


def test_stream_output_yields_structured_events(tmp_path: Path) -> None:
    task_id = "20260521-143022-aabbcc"
    task_dir = _make_task_dir(tmp_path / "tasks", task_id)
    (task_dir / "output.log").write_text("alpha\nbeta\n")

    events = list(TaskReader(tmp_path).stream_output(task_id))

    assert events == [
        {"type": "status", "status": "success", "queue_position": None, "is_cancellable": False},
        {"type": "line", "line": "alpha"},
        {"type": "line", "line": "beta"},
        {
            "type": "done",
            "status": "success",
            "exit_code": 0,
            "failure": None,
        },
    ]


def test_a_quiet_stream_sends_a_heartbeat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A heartbeat write is how a stream finds out its client went away."""
    task_id = "20260521-143022-aabbcc"
    _make_task_dir(tmp_path / "tasks", task_id, status="running")
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(task_reader_module.time, "monotonic", lambda: next(clock))

    stream = (event for event in TaskReader(tmp_path).stream_output(task_id) if not isinstance(event, Pause))

    assert next(stream)["type"] == "status"
    assert next(stream) is None


def test_stream_waits_across_queued_running_and_success(
    tmp_path: Path,
) -> None:
    task_id = "20260521-143022-aabbcc"
    store = TaskStore(tmp_path)
    store.create_queued(
        {
            "task_id": task_id,
            "command": "build",
            "args": {},
            "queued_at": "2026-05-21T14:30:22+00:00",
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "failure": None,
        }
    )
    polls = 0

    def advance_task(_interval: float) -> None:
        nonlocal polls
        polls += 1
        if polls == 1:
            store.transition(
                task_id,
                TaskStatus.QUEUED,
                TaskStatus.RUNNING,
                {"started_at": "2026-05-21T14:30:23+00:00"},
            )
        elif polls == 2:
            store.transition(
                task_id,
                TaskStatus.RUNNING,
                TaskStatus.SUCCESS,
                {
                    "finished_at": "2026-05-21T14:30:24+00:00",
                    "exit_code": 0,
                },
            )

    events = _events_between_pauses(TaskReader(tmp_path).stream_output(task_id), advance_task)

    assert [event["type"] for event in events] == ["status", "status", "status", "done"]
    assert [event["status"] for event in events] == [
        "queued",
        "running",
        "success",
        "success",
    ]
    assert events[-1]["exit_code"] == 0


def _events_between_pauses(stream, on_pause) -> list:
    """The stream's events, calling `on_pause` with each pause's seconds instead of waiting."""
    events = []
    for event in stream:
        if isinstance(event, Pause):
            on_pause(event.seconds)
        else:
            events.append(event)
    return events


def test_stream_waits_for_queued_cancellation(
    tmp_path: Path,
) -> None:
    task_id = "20260521-143022-aabbcc"
    store = TaskStore(tmp_path)
    store.create_queued(
        {
            "task_id": task_id,
            "command": "build",
            "args": {},
            "queued_at": "2026-05-21T14:30:22+00:00",
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "failure": None,
        }
    )

    def cancel_task(_interval: float) -> None:
        store.transition(task_id, TaskStatus.QUEUED, TaskStatus.KILLED)

    events = _events_between_pauses(TaskReader(tmp_path).stream_output(task_id), cancel_task)

    assert [event["status"] for event in events] == ["queued", "killed", "killed"]
    assert events[-1]["type"] == "done"


def test_queued_setup_task_is_available_for_resume(tmp_path: Path) -> None:
    from admin.backend.api.v1.setup import running_setup_task

    task_id = "20260521-143022-aabbcc"
    TaskStore(tmp_path).create_queued(
        {
            "task_id": task_id,
            "command": "wizard-setup",
            "args": {},
            "queued_at": "2026-05-21T14:30:22+00:00",
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "failure": None,
        }
    )

    assert running_setup_task(tmp_path).task_id == task_id


def test_reader_derives_queue_positions_from_fifo_order(tmp_path: Path) -> None:
    task_ids = [
        "20260521-143022-ffffff",
        "20260521-143022-000000",
        "20260521-143022-aaaaaa",
    ]
    for sequence, task_id in enumerate(task_ids, start=1):
        task_dir = _make_task_dir(tmp_path / "tasks", task_id, status="queued")
        meta = json.loads((task_dir / "meta.json").read_text())
        meta["queue_sequence"] = sequence
        (task_dir / "meta.json").write_text(json.dumps(meta))

    tasks = {task.task_id: task for task in TaskReader(tmp_path).list_tasks()}

    assert [tasks[task_id].queue_position for task_id in task_ids] == [1, 2, 3]
    assert TaskReader(tmp_path).read_task(task_ids[1]).queue_position == 2


def test_reader_ignores_staged_task_dirs(tmp_path: Path) -> None:
    task_id = "20260521-143022-aabbcc"
    _make_task_dir(tmp_path / "tasks", task_id)
    staged_dir = tmp_path / "tasks" / ".20260521-143022-bbccdd.tmp"
    staged_dir.mkdir()
    (staged_dir / "meta.json").write_text(
        json.dumps(
            {
                "task_id": "20260521-143022-bbccdd",
                "command": "build",
                "args": {},
                "started_at": "2026-05-21T14:30:22+00:00",
                "finished_at": None,
                "exit_code": None,
            }
        )
    )
    (staged_dir / "status").write_text("running")

    tasks = TaskReader(tmp_path).list_tasks()

    assert [task.task_id for task in tasks] == [task_id]


def test_reader_ignores_invalid_task_dirs(tmp_path: Path) -> None:
    task_id = "20260521-143022-aabbcc"
    _make_task_dir(tmp_path / "tasks", task_id)
    invalid_dir = tmp_path / "tasks" / "not-a-task"
    invalid_dir.mkdir()
    (invalid_dir / "meta.json").write_text(
        json.dumps(
            {
                "task_id": "20260521-143022-bbccdd",
                "command": "build",
                "args": {},
                "started_at": "2026-05-21T14:30:22+00:00",
                "finished_at": None,
                "exit_code": None,
            }
        )
    )
    (invalid_dir / "status").write_text("running")

    tasks = TaskReader(tmp_path).list_tasks()

    assert [task.task_id for task in tasks] == [task_id]


def test_reader_excludes_unlisted_commands_before_the_limit_cut(tmp_path: Path) -> None:
    _make_task_dir(
        tmp_path / "tasks",
        "20260521-143022-aabbcc",
        started_at="2026-05-21T14:30:22+00:00",
    )
    for suffix, started_at in (
        ("ddeeff", "2026-05-21T15:00:00+00:00"),
        ("eeff00", "2026-05-21T15:06:00+00:00"),
    ):
        _make_task_dir(
            tmp_path / "tasks",
            f"20260521-150000-{suffix}",
            command="fetch-all-app-updates",
            started_at=started_at,
        )

    tasks = TaskReader(tmp_path).list_tasks(limit=1)

    assert [task.command for task in tasks] == ["build"]


def test_reader_includes_unlisted_commands_on_request(tmp_path: Path) -> None:
    _make_task_dir(tmp_path / "tasks", "20260521-143022-aabbcc")
    _make_task_dir(
        tmp_path / "tasks",
        "20260521-150000-ddeeff",
        command="fetch-all-app-updates",
        started_at="2026-05-21T15:00:00+00:00",
    )

    tasks = TaskReader(tmp_path).list_tasks(include_unlisted=True)

    assert sorted(task.command for task in tasks) == ["build", "fetch-all-app-updates"]


def test_reader_returns_only_allowlisted_failure_message(tmp_path: Path) -> None:
    task_id = "20260521-143022-aabbcc"
    task_dir = _make_task_dir(tmp_path / "tasks", task_id, status="failed")
    meta = json.loads((task_dir / "meta.json").read_text())
    meta["failure"] = {
        "code": "arbitrary_internal_error",
        "message": "database-password-must-not-leak",
    }
    (task_dir / "meta.json").write_text(json.dumps(meta))

    task = TaskReader(tmp_path).read_task(task_id)

    assert task.failure is not None
    assert task.failure.code == "command_failed"
    assert task.failure.message == "Task command failed."
    assert "database-password" not in str(task.as_dict())


def test_collapse_cr_no_cr() -> None:
    assert collapse_cr("hello world") == "hello world"


def test_collapse_cr_takes_last_segment() -> None:
    assert collapse_cr("[50%]\r[60%]\r[70%]") == "[70%]"


def test_collapse_cr_leading_cr() -> None:
    assert collapse_cr("\rUpdating [93%]") == "Updating [93%]"


def test_collapse_cr_trailing_cr_ignored() -> None:
    assert collapse_cr("[100%]\r") == "[100%]"


def test_collapse_cr_crlf_keeps_text() -> None:
    # dpkg/apt emit CRLF line endings without a TTY; the \r must not blank the
    # line out (this is what produced a wall of empty rows in the setup wizard).
    assert collapse_cr("Unpacking package\r") == "Unpacking package"


def test_collapse_cr_cleared_progress_padding() -> None:
    # apt clears a progress line by overwriting it with spaces after a \r; the
    # padding must collapse away to the last real segment, not leak spaces.
    assert collapse_cr("Fetching\r        ") == "Fetching"


def test_collapse_cr_all_whitespace_segments() -> None:
    assert collapse_cr("   \r   ") == ""


def test_read_output_crlf_lines_not_blank(tmp_path: Path) -> None:
    # Regression: CRLF-terminated apt/dpkg output used to render as empty rows.
    task_id = "20260521-143022-aabbcc"
    task_dir = _make_task_dir(tmp_path / "tasks", task_id)
    (task_dir / "output.log").write_bytes(b"Setting up mariadb\r\nUnpacking redis\r\n")

    reader = TaskReader(tmp_path)
    with patch("os.kill", return_value=None):
        result = reader.read_output(task_id, lines=200)

    assert result == ["Setting up mariadb", "Unpacking redis"]


def test_read_output_collapses_cr_lines(tmp_path: Path) -> None:
    task_id = "20260521-143022-aabbcc"
    task_dir = _make_task_dir(tmp_path / "tasks", task_id)
    # Simulate progress bar: three \r-terminated updates, then \n
    raw = b"[50%]\r[60%]\r[70%]\nDone\n"
    (task_dir / "output.log").write_bytes(raw)

    reader = TaskReader(tmp_path)
    with patch("os.kill", return_value=None):
        result = reader.read_output(task_id, lines=200)

    assert result == ["[70%]", "Done"]


def test_retention_keeps_listed_tasks_and_prunes_unlisted_ones(tmp_path: Path) -> None:
    tasks_dir = tmp_path / "tasks"
    tasks_dir.mkdir()
    total = UNLISTED_TASK_RETENTION_LIMIT + 1
    for command, suffix in (("build", "aaaaaa"), ("fetch-all-app-updates", "bbbbbb")):
        for i in range(total):
            task_dir = tasks_dir / f"20260521-{i:06d}-{suffix}"
            task_dir.mkdir()
            finished_at = f"2026-05-21T00:{i // 60:02d}:{i % 60:02d}+00:00"
            meta = {"task_id": task_dir.name, "command": command, "args": {}, "finished_at": finished_at}
            (task_dir / "meta.json").write_text(json.dumps(meta))
            (task_dir / "status").write_text("success")

    with patch("pilot.internal.tasks.runner.task_workers.wake", return_value=True):
        TaskRunner(tmp_path).run("build", {})

    finished = [
        entry.name
        for entry in tasks_dir.iterdir()
        if entry.is_dir() and (entry / "status").read_text() == "success"
    ]
    assert len([name for name in finished if name.endswith("aaaaaa")]) == total
    assert len([name for name in finished if name.endswith("bbbbbb")]) == UNLISTED_TASK_RETENTION_LIMIT
    assert not (tasks_dir / "20260521-000000-bbbbbb").exists()


def test_a_running_task_stream_ends_when_the_worker_drains(tmp_path: Path) -> None:
    """Otherwise an open dashboard holds every Admin restart for the full graceful timeout."""
    task_id = "20260521-143022-aabbcc"
    task_dir = _make_task_dir(tmp_path / "tasks", task_id, status="running")
    (task_dir / "output.log").write_text("alpha\n")

    with patch("os.kill", return_value=None):
        events = list(TaskReader(tmp_path).stream_output(task_id, should_stop=lambda: True))

    assert {"type": "line", "line": "alpha"} in events
    assert all(event["type"] != "done" for event in events)


def test_provisioning_site_names_cover_active_site_creation_only(tmp_path: Path) -> None:
    tasks = tmp_path / "tasks"
    for task_id, command, args, status in [
        ("20260521-143022-aaaaaa", "new-site", {"name": "new.local"}, "running"),
        ("20260521-143023-bbbbbb", "clone-site", {"site": "source.local", "name": "copy.local"}, "running"),
        ("20260521-143024-cccccc", "new-site", {"name": "done.local"}, "success"),
        ("20260521-143025-dddddd", "backup-site", {"site": "backup.local"}, "running"),
    ]:
        task_dir = _make_task_dir(tasks, task_id, status=status, command=command)
        meta = json.loads((task_dir / "meta.json").read_text())
        (task_dir / "meta.json").write_text(json.dumps({**meta, "args": args}))

    with patch("os.kill", return_value=None):
        names = TaskReader(tmp_path).get_provisioning_site_names()

    assert names == {"new.local", "copy.local"}


def test_task_registry_rejects_a_duplicate_command(monkeypatch: pytest.MonkeyPatch) -> None:
    from pilot.tasks.build import BuildTask

    class OtherBuildTask(BuildTask):
        pass

    monkeypatch.setattr(task_runner_module, "discover_tasks", lambda: [BuildTask, BuildTask, OtherBuildTask])

    with pytest.raises(ValueError, match="'build' is declared by both"):
        task_runner_module.task_registry.__wrapped__()
