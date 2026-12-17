from __future__ import annotations

import logging
from typing import Literal, TypedDict

from flask import Blueprint, jsonify, request

from admin.backend.api.requests import ApiRequest
from admin.backend.api.responses import error_response
from pilot.core.bench import Bench
from pilot.core.server import Server
from pilot.exceptions import CronError, TaskConflictError
from pilot.internal.git import GitRepo
from pilot.tasks.update_cli import UpdateCliTask


class AppUpdate(TypedDict):
    name: str
    branch: str
    commits_behind: int
    commits_ahead: int
    remote_commit: str
    local_commit: str
    last_fetched: float | None


class AppUpdates(TypedDict):
    apps: list[AppUpdate]


class CliDevUpdate(TypedDict):
    current_version: Literal["dev"]
    is_dev: Literal[True]
    branch: str
    commits_behind: int
    update_available: bool
    local_commit: str
    remote_commit: str
    last_fetched: float | None
    auto_update: bool


class CliReleaseUpdate(TypedDict):
    current_version: str
    is_dev: Literal[False]
    update_available: bool
    latest_version: str | None
    restarts_admin: bool
    auto_update: bool


updates_bp = Blueprint("updates", __name__)


@updates_bp.get("/app-updates")
def get_app_updates():
    """Show the known app updates."""
    try:
        return jsonify({"apps": _app_updates(fetch=False)})
    except Exception:
        return error_response("app_updates_unavailable", "Could not read app updates.", 500)


@updates_bp.post("/app-update-checks")
def check_app_updates():
    """Fetch and show the app updates."""
    try:
        return jsonify({"apps": _app_updates(fetch=True)})
    except Exception:
        return error_response("app_update_check_failed", "Could not check for app updates.", 500)


def _app_updates(*, fetch: bool) -> list[dict]:
    """The update state of each app."""
    bench_root = ApiRequest.get_bench_root()
    bench = Bench(bench_root)

    apps_info = []
    for app in bench.apps():
        if not app.is_cloned or app.is_linked:
            continue
        repo = GitRepo(app.path)
        branch = app.config.branch or repo.branch
        if fetch:
            repo.fetch(branch, timeout=60)
        apps_info.append(_app_info(app.config.name, branch, repo))
    return apps_info


def _app_info(name: str, branch: str, repo: GitRepo) -> dict:
    """The update state of one app."""
    remote_ref = f"origin/{branch}"
    return {
        "name": name,
        "branch": branch,
        "commits_behind": repo.count(f"HEAD..{remote_ref}"),
        "commits_ahead": repo.count(f"{remote_ref}..HEAD"),
        "remote_commit": repo.commit_subject(remote_ref),
        "local_commit": repo.commit_subject("HEAD"),
        "last_fetched": repo.last_fetched,
    }


@updates_bp.get("/cli-updates")
def get_cli_update():
    """Show the known Pilot update."""
    try:
        return jsonify(_cli_update(fetch=False))
    except Exception:
        return error_response("cli_update_unavailable", "Could not read CLI update status.", 500)


@updates_bp.post("/cli-updates/actions/install")
def install_cli_update():
    """Queue a Pilot update."""
    try:
        return ApiRequest.queue_task(UpdateCliTask, ApiRequest.get_bench())
    except TaskConflictError as error:
        return error_response("task_conflict", str(error), 409)


@updates_bp.post("/cli-update-checks")
def check_cli_update():
    """Fetch and show the Pilot update."""
    try:
        return jsonify(_cli_update(fetch=True))
    except Exception:
        logging.exception("Could not check for a CLI update")
        return error_response("cli_update_check_failed", "Could not check for a CLI update.", 500)


@updates_bp.patch("/cli-auto-update")
def set_cli_auto_update():
    """Turn automatic Pilot updates on or off for the host."""
    import pilot

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get("enabled"), bool):
        return error_response("malformed_request", "Expected an enabled boolean.", 400)
    if pilot.is_dev_build:
        return error_response(
            "auto_update_unavailable", "Automatic updates are unavailable for source installs.", 409
        )
    auto_update = Server().auto_update
    try:
        if data["enabled"]:
            auto_update.enable()
        else:
            auto_update.disable()
    except (CronError, OSError) as error:
        return error_response("auto_update_failed", str(error), 500)
    return jsonify({"auto_update": auto_update.is_enabled})


def _cli_update(*, fetch: bool) -> dict:
    """The Pilot update state."""
    import pilot

    result = _cli_update_dev(fetch=fetch) if pilot.is_dev_build else _cli_update_release(fetch=fetch)
    result["auto_update"] = Server().auto_update.is_enabled
    return result


def _cli_update_dev(*, fetch: bool) -> dict:
    """The update state of a dev checkout."""
    repo = GitRepo(Server().root)
    branch = repo.branch
    if fetch:
        repo.fetch(branch, timeout=60)

    behind = repo.count(f"HEAD..origin/{branch}")
    return {
        "current_version": "dev",
        "is_dev": True,
        "branch": branch,
        "commits_behind": behind,
        "update_available": behind > 0,
        "local_commit": repo.commit_subject("HEAD"),
        "remote_commit": repo.commit_subject(f"origin/{branch}"),
        "last_fetched": repo.last_fetched,
    }


def _cli_update_release(*, fetch: bool) -> dict:
    """The update state of a release install."""
    import pilot
    from pilot.managers.processes.base import ManagedProcessManager
    from pilot.managers.processes.local import ProcessManager

    bench = ApiRequest.get_bench()
    result = {
        "current_version": pilot.__version__,
        "is_dev": False,
        "update_available": False,
        "latest_version": None,
        # Under `pilot start` nothing can restart the admin, so the operator must.
        "restarts_admin": isinstance(ProcessManager.detect_admin_manager(bench), ManagedProcessManager),
    }
    if fetch:
        from pilot.updater import update_available

        available, latest = update_available()
        result["update_available"] = available
        result["latest_version"] = latest
    return result
