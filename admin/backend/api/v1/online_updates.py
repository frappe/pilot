from __future__ import annotations

from quart import Blueprint, jsonify

from admin.backend.api.errors import ApiProblem
from admin.backend.api.requests import ApiRequest
from admin.backend.api.v1.types.migrations import OnlineUpdateState
from pilot.core.bench.online_update_record import OnlineUpdateRecord
from pilot.tasks.online_update import OnlineUpdateTask

online_updates_bp = Blueprint("online_updates", __name__)

MAX_WATCH_SECONDS = 3600


@online_updates_bp.post("")
def create_online_update():
    """Queue an update of every app that keeps the sites serving."""
    body = ApiRequest.read_json() or {}
    if not isinstance(body, dict):
        raise ApiProblem("malformed_request", "Expected a JSON object.", 400)
    args = {"force": bool(body.get("force"))}
    if "watch" in body:
        args["watch"] = _get_watch_seconds(body["watch"])
    return ApiRequest.queue_task(OnlineUpdateTask, ApiRequest.get_bench(), **args)


def _get_watch_seconds(value: object) -> int:
    """The seconds to watch the new release."""
    if type(value) is not int or not 1 <= value <= MAX_WATCH_SECONDS:
        message = f"`watch` must be a whole number of seconds from 1 to {MAX_WATCH_SECONDS}."
        raise ApiProblem("invalid_fields", message, 422)
    return value


@online_updates_bp.get("/current")
def current_online_update():
    """Show the online update that runs, was interrupted, or has steps left; null when there is none."""
    record = OnlineUpdateRecord.load(ApiRequest.get_bench_root())
    if record is None:
        return jsonify(None)
    return jsonify(OnlineUpdateState(phase=record.phase.value, is_blocking=record.is_blocking))


@online_updates_bp.post("/actions/recover")
def recover_online_update():
    """Queue the recovery of an interrupted online update."""
    bench = ApiRequest.get_bench()
    if OnlineUpdateRecord.load(bench.path) is None:
        raise ApiProblem("nothing_to_recover", "There is no online update to recover.", 409)
    return ApiRequest.queue_task(OnlineUpdateTask, bench, recover=True)
