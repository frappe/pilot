from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from quart import Quart

from admin.backend.api.body import install_body_reader
from admin.backend.api.errors import install_api_error_handlers
from admin.backend.api.v1.tasks import task_worker_bp, tasks_bp
from pilot.core.bench import Bench
from pilot.exceptions import TaskNotFoundError
from pilot.internal.tasks.store import TaskStore
from pilot.internal.tasks.worker_state import WorkerIntent, WorkerStore
from pilot.managers.task.models import TaskStatus
from tests.pilot.commands.test_commands import make_bench

TASK_ID = "20260715-120000-aabbcc"
RETRY_TASK_ID = "20260715-120100-ddeeff"


def client(bench_root: Path):
    app = Quart(__name__)
    install_body_reader(app)
    app.config["BENCH_ROOT"] = bench_root
    app.register_blueprint(tasks_bp, url_prefix="/api/v1/tasks")
    app.register_blueprint(task_worker_bp, url_prefix="/api/v1")
    install_api_error_handlers(app)
    return app.test_client()


def create_task(
    bench_root: Path,
    task_id: str = TASK_ID,
    status: TaskStatus = TaskStatus.QUEUED,
    args: dict | None = None,
    command: str = "build",
    queued_at: str = "2026-07-15T12:00:00+00:00",
) -> None:
    store = TaskStore(bench_root)
    store.create_queued(
        {
            "task_id": task_id,
            "command": command,
            "args": args or {"app": "frappe"},
            "command_argv": ["bench", "build", "--app", "frappe"],
            "queued_at": queued_at,
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "failure": None,
            "bench_root": str(bench_root),
        }
    )
    if status != TaskStatus.QUEUED:
        store.transition(task_id, TaskStatus.QUEUED, TaskStatus.RUNNING)
    if status in {TaskStatus.SUCCESS, TaskStatus.FAILED, TaskStatus.KILLED}:
        store.transition(
            task_id,
            TaskStatus.RUNNING,
            status,
            {
                "finished_at": "2026-07-15T12:00:02+00:00",
                "exit_code": 0 if status == TaskStatus.SUCCESS else 1,
            },
        )


def test_tasks_cannot_be_submitted_directly(tmp_path: Path) -> None:
    response = client(tmp_path).post("/api/v1/tasks", json={"command": "build"})

    assert response.status_code == 405


def test_list_rejects_unknown_status_filter(tmp_path: Path) -> None:
    response = client(tmp_path).get("/api/v1/tasks?status=unknown")

    assert response.status_code == 422
    assert response.get_json()["error"]["code"] == "invalid_task_status"


def test_list_honors_the_limit_parameter(tmp_path: Path) -> None:
    create_task(tmp_path)
    create_task(tmp_path, task_id=RETRY_TASK_ID)

    response = client(tmp_path).get("/api/v1/tasks?limit=1")

    assert response.status_code == 200
    assert len(response.get_json()) == 1


def test_list_filters_by_status_before_the_limit(tmp_path: Path) -> None:
    create_task(tmp_path)
    create_task(
        tmp_path, task_id=RETRY_TASK_ID, status=TaskStatus.SUCCESS, queued_at="2026-07-15T12:01:00+00:00"
    )

    response = client(tmp_path).get("/api/v1/tasks?status=queued&limit=1")

    assert [task["task_id"] for task in response.get_json()] == [TASK_ID]


def test_list_rejects_an_invalid_limit(tmp_path: Path) -> None:
    for limit in ("abc", "0", "-5", "²", "9" * 10_000):
        response = client(tmp_path).get(f"/api/v1/tasks?limit={limit}")

        assert response.status_code == 422
        assert response.get_json()["error"]["code"] == "invalid_task_limit"


def test_list_excludes_polling_tasks(tmp_path: Path) -> None:
    create_task(tmp_path)
    create_task(tmp_path, task_id=RETRY_TASK_ID, command="fetch-all-app-updates")

    response = client(tmp_path).get("/api/v1/tasks")

    assert response.status_code == 200
    assert [task["command"] for task in response.get_json()] == ["build"]


def test_task_detail_is_a_resource_without_embedded_output(tmp_path: Path) -> None:
    create_task(tmp_path)

    response = client(tmp_path).get(f"/api/v1/tasks/{TASK_ID}")

    assert response.status_code == 200
    assert response.get_json()["task_id"] == TASK_ID
    assert "task" not in response.get_json()
    assert "output" not in response.get_json()


def test_task_detail_exposes_queue_position_and_safe_failure(tmp_path: Path) -> None:
    create_task(tmp_path)
    queued = client(tmp_path).get(f"/api/v1/tasks/{TASK_ID}").get_json()
    store = TaskStore(tmp_path)
    store.transition(
        TASK_ID,
        TaskStatus.QUEUED,
        TaskStatus.RUNNING,
        {"started_at": "2026-07-15T12:00:01+00:00"},
    )
    store.transition(
        TASK_ID,
        TaskStatus.RUNNING,
        TaskStatus.FAILED,
        {
            "finished_at": "2026-07-15T12:00:02+00:00",
            "exit_code": 1,
            "failure": {"code": "unknown", "message": "secret text"},
        },
    )
    failed = client(tmp_path).get(f"/api/v1/tasks/{TASK_ID}").get_json()

    assert queued["queue_position"] == 1
    assert queued["failure"] is None
    assert failed["queue_position"] is None
    assert failed["failure"] == {
        "code": "command_failed",
        "message": "Task command failed.",
    }
    assert "secret text" not in str(failed)


def test_cancel_returns_no_content(tmp_path: Path) -> None:
    create_task(tmp_path)

    response = client(tmp_path).delete(f"/api/v1/tasks/{TASK_ID}")

    assert response.status_code == 204
    assert response.get_data() == b""
    assert TaskStore(tmp_path).read_status(TASK_ID) == TaskStatus.KILLED


def test_cancel_rejects_a_task_that_is_no_longer_active(tmp_path: Path) -> None:
    create_task(tmp_path, status=TaskStatus.SUCCESS)

    response = client(tmp_path).delete(f"/api/v1/tasks/{TASK_ID}")

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "task_not_active"


def retry(bench_root: Path, task_id: str = TASK_ID):
    with patch("admin.backend.api.v1.tasks.ApiRequest.get_bench", return_value=make_bench(bench_root)):
        return client(bench_root).post(f"/api/v1/tasks/{task_id}/actions/retry")


def test_retry_returns_queued_task_and_location(tmp_path: Path) -> None:
    create_task(tmp_path, status=TaskStatus.SUCCESS)

    response = retry(tmp_path)

    retried_id = response.get_json()["task_id"]
    assert response.status_code == 202
    assert retried_id != TASK_ID
    assert response.headers["Location"] == f"/api/v1/tasks/{retried_id}"
    assert response.get_json()["status"] == "queued"
    assert TaskStore(tmp_path).read_metadata(retried_id)["args"] == {"app": "frappe"}


def test_retry_queues_through_the_task_class(tmp_path: Path) -> None:
    """A retry gets the callbacks and audit entry that Task.queue gives a new task."""
    create_task(
        tmp_path, status=TaskStatus.FAILED, command="setup-letsencrypt", args={"site": "site1.localhost"}
    )

    with patch.object(Bench, "audit_action") as audit_action:
        response = retry(tmp_path)

    retried_id = response.get_json()["task_id"]
    callbacks = json.loads((TaskStore(tmp_path).task_dir(retried_id) / "callbacks.json").read_text())
    disable_ssl = {"operation": "disable-site-ssl", "args": {"site": "site1.localhost"}}
    assert callbacks == {"on_failure": disable_ssl, "on_cancel": disable_ssl}
    audit_action.assert_called_once()
    assert audit_action.call_args.args[1]["event"] == "queued"
    assert audit_action.call_args.args[1]["task_id"] == retried_id


def test_retry_refuses_a_task_whose_resource_is_held(tmp_path: Path) -> None:
    create_task(
        tmp_path, status=TaskStatus.FAILED, command="setup-letsencrypt", args={"site": "site1.localhost"}
    )
    assert retry(tmp_path).status_code == 202

    response = retry(tmp_path)

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "task_conflict"


def test_retry_rejects_a_task_with_unknown_args(tmp_path: Path) -> None:
    create_task(tmp_path, status=TaskStatus.FAILED, args={"app": "frappe", "stray": "value"})

    response = retry(tmp_path)

    assert response.status_code == 422
    assert response.get_json()["error"]["code"] == "invalid_task"


def test_retry_rejects_a_task_that_was_given_a_secret(tmp_path: Path) -> None:
    """The secret is not kept, so a retry would run without it."""
    create_task(
        tmp_path,
        status=TaskStatus.SUCCESS,
        args={"site": "site1.localhost", "admin_password": "[redacted]"},
    )

    response = client(tmp_path).post(f"/api/v1/tasks/{TASK_ID}/actions/retry")

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "fresh_credentials_required"


def test_retry_failed_new_site_preserves_apps_and_uses_new_password(tmp_path: Path) -> None:
    from tests.pilot.commands.test_commands import make_bench

    make_bench(tmp_path).config.write(tmp_path)
    original = {
        "name": "site1.localhost",
        "apps": ["erpnext", "hrms", "custom_app"],
        "admin_password": "[redacted]",
    }
    create_task(tmp_path, status=TaskStatus.FAILED, args=original, command="new-site")

    def enqueue(*args, **kwargs):
        create_task(tmp_path, RETRY_TASK_ID, args=original, command="new-site")
        return RETRY_TASK_ID

    with (
        patch("admin.backend.api.v1.sites.core.new_site_name_error", return_value=None),
        patch("admin.backend.api.v1.sites.core.NewSiteTask.queue", side_effect=enqueue) as queue,
    ):
        response = client(tmp_path).post(f"/api/v1/tasks/{TASK_ID}/actions/retry")

    assert response.status_code == 202
    assert response.get_json()["task_id"] == RETRY_TASK_ID
    assert response.headers["Location"] == f"/api/v1/tasks/{RETRY_TASK_ID}"
    assert queue.call_args.kwargs["name"] == "site1.localhost"
    assert queue.call_args.kwargs["apps"] == ["erpnext", "hrms", "custom_app"]
    assert queue.call_args.kwargs["admin_password"] not in ("", "[redacted]")
    assert len(queue.call_args.kwargs["admin_password"]) >= 16


def test_retry_new_site_requires_a_failed_attempt(tmp_path: Path) -> None:
    create_task(
        tmp_path,
        status=TaskStatus.SUCCESS,
        args={"name": "site1.localhost", "apps": ["erpnext"], "admin_password": "[redacted]"},
        command="new-site",
    )
    with patch("admin.backend.api.v1.sites.core.NewSiteTask.queue") as queue:
        response = client(tmp_path).post(f"/api/v1/tasks/{TASK_ID}/actions/retry")

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "task_not_failed"
    queue.assert_not_called()


def test_retry_new_site_rejects_incomplete_cleanup(tmp_path: Path) -> None:
    create_task(
        tmp_path,
        status=TaskStatus.FAILED,
        args={"name": "site1.localhost", "apps": ["erpnext"], "admin_password": "[redacted]"},
        command="new-site",
    )
    site = tmp_path / "sites" / "site1.localhost"
    site.mkdir(parents=True)
    (site / "site_config.json").write_text('{"db_name":"partial"}')

    with patch("admin.backend.api.v1.sites.core.NewSiteTask.queue") as queue:
        response = client(tmp_path).post(f"/api/v1/tasks/{TASK_ID}/actions/retry")

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "site_cleanup_incomplete"
    assert (site / "site_config.json").exists()
    queue.assert_not_called()


def test_retry_new_site_rejects_pending_creation_owner(tmp_path: Path) -> None:
    from pilot.core.site.creation import SiteCreationOwner

    create_task(
        tmp_path,
        status=TaskStatus.FAILED,
        args={"name": "site1.localhost", "apps": ["erpnext"], "admin_password": "[redacted]"},
        command="new-site",
    )
    with SiteCreationOwner(tmp_path, "site1.localhost").locked() as owner:
        owner.claim(TASK_ID)

    with patch("admin.backend.api.v1.sites.core.NewSiteTask.queue") as queue:
        response = client(tmp_path).post(f"/api/v1/tasks/{TASK_ID}/actions/retry")

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "site_cleanup_incomplete"
    queue.assert_not_called()


def test_retry_rejects_an_active_task(tmp_path: Path) -> None:
    create_task(tmp_path)

    response = client(tmp_path).post(f"/api/v1/tasks/{TASK_ID}/actions/retry")

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "task_not_finished"


def test_missing_task_is_rejected_before_sse_response(tmp_path: Path) -> None:
    with patch(
        "admin.backend.api.v1.tasks.TaskReader.read_task",
        side_effect=TaskNotFoundError(f"Task not found: {TASK_ID}"),
    ):
        response = client(tmp_path).get(f"/api/v1/tasks/{TASK_ID}/events")

    assert response.status_code == 404
    assert response.mimetype == "application/json"


def test_events_keep_status_updates_out_of_output_event_ids(tmp_path: Path) -> None:
    create_task(tmp_path)
    events = iter(
        [
            {"type": "status", "status": "queued", "queue_position": 1},
            {"type": "line", "line": "started"},
            {
                "type": "done",
                "status": "success",
                "exit_code": 0,
                "failure": None,
            },
        ]
    )
    with patch(
        "admin.backend.api.v1.tasks.TaskReader.stream_output",
        return_value=events,
    ):
        response = client(tmp_path).get(f"/api/v1/tasks/{TASK_ID}/events")

    blocks = response.get_data(as_text=True).strip().split("\n\n")
    assert blocks[0].startswith("data: ")
    assert "id:" not in blocks[0]
    assert blocks[1].startswith("id: 1\n")
    assert blocks[2].startswith("id: 2\n")


def test_output_content_is_a_download(tmp_path: Path) -> None:
    create_task(tmp_path)
    envelope = "<14>1 2026-07-15T12:00:00Z host build 123 - - "
    (tmp_path / "tasks" / TASK_ID / "output.log").write_text(
        f"{envelope}[50%]\r{envelope}[100%]\n{envelope}task output\n",
        encoding="utf-8",
    )

    response = client(tmp_path).get(f"/api/v1/tasks/{TASK_ID}/output/content")

    assert response.status_code == 200
    assert response.get_data(as_text=True) == "[100%]\ntask output\n"
    disposition = response.headers["Content-Disposition"]
    assert disposition.startswith("attachment;")
    assert f"{TASK_ID}_output.log" in disposition


def test_task_worker_status_is_a_resource(tmp_path: Path) -> None:
    response = client(tmp_path).get("/api/v1/task-worker")

    assert response.status_code == 200
    assert response.get_json() == {
        "active": False,
        "desired": "running",
        "queued_tasks": 0,
        "running_tasks": 0,
        "status": "not-started",
        "uncertain": False,
    }


def test_stop_task_worker_persists_intent_without_signalling_processes(
    tmp_path: Path,
) -> None:
    with (
        patch("pilot.internal.tasks.worker.task_workers.wake", return_value=True) as wake,
        patch("pilot.internal.tasks.worker.task_workers.start") as start,
        patch("pilot.internal.tasks.worker.task_workers.request_drain") as drain,
    ):
        response = client(tmp_path).post("/api/v1/task-worker/actions/stop")

    assert response.status_code == 202
    assert response.headers["Location"] == "/api/v1/task-worker"
    assert response.get_json()["desired"] == "stopped"
    assert WorkerStore(tmp_path).read_intent() == WorkerIntent.STOPPED
    wake.assert_called_once_with(tmp_path)
    start.assert_not_called()
    drain.assert_not_called()


def test_start_task_worker_persists_intent_and_wakes_existing_thread(
    tmp_path: Path,
) -> None:
    WorkerStore(tmp_path).write_intent(WorkerIntent.STOPPED)
    with (
        patch("pilot.internal.tasks.worker.task_workers.wake", return_value=True) as wake,
        patch("pilot.internal.tasks.worker.task_workers.start") as start,
    ):
        response = client(tmp_path).post("/api/v1/task-worker/actions/start")

    assert response.status_code == 202
    assert response.headers["Location"] == "/api/v1/task-worker"
    assert response.get_json()["desired"] == "running"
    assert WorkerStore(tmp_path).read_intent() == WorkerIntent.RUNNING
    wake.assert_called_once_with(tmp_path)
    start.assert_not_called()
