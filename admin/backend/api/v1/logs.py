from __future__ import annotations

import json
from typing import TypedDict

from quart import Blueprint, Response, jsonify, request

from admin.backend.api.requests import ApiRequest
from admin.backend.api.responses import error_response
from admin.backend.api.streams import event_stream
from admin.backend.draining import is_draining
from admin.backend.providers.server.logs import LogProvider
from pilot.internal.streams import Pause


class LogFile(TypedDict):
    filename: str
    size_bytes: int
    last_modified: str
    process_name: str
    line_count: int
    has_errors: bool


class LogTail(TypedDict):
    filename: str
    lines: list[str]
    lines_count: int
    search: str


class LogLineEvent(TypedDict):
    line: str


class LogErrorEvent(TypedDict):
    error: str


logs_bp = Blueprint("logs", __name__)


@logs_bp.get("")
def index():
    """List the log files."""
    bench_root = ApiRequest.get_bench_root()
    try:
        log_files = LogProvider(bench_root).get_all()
    except Exception:
        return error_response("logs_unavailable", "Could not read logs.", 500)

    return jsonify(
        [
            {
                "filename": lf.filename,
                "size_bytes": lf.size_bytes,
                "last_modified": lf.last_modified.isoformat(),
                "process_name": lf.process_name,
                "line_count": lf.line_count,
                "has_errors": lf.has_errors,
            }
            for lf in log_files
        ]
    )


@logs_bp.route("/<path:filename>")
def viewer(filename: str):
    """Show the matching lines of a log file."""
    bench_root = ApiRequest.get_bench_root()
    search = request.args.get("search", "").strip()

    try:
        lines_param = int(request.args.get("lines", 200))
    except ValueError:
        lines_param = 200
    lines_param = min(lines_param, 5000)

    try:
        provider = LogProvider(bench_root)
        lines = provider.tail_file(filename, lines_param)
        if search:
            search_lower = search.lower()
            lines = [line for line in lines if search_lower in line.lower()]
    except ValueError:
        return error_response("invalid_log", "Invalid log filename.", 422)
    except Exception:
        return error_response("log_unavailable", "Could not read the log.", 500)

    return jsonify(
        {
            "filename": filename,
            "lines": lines,
            "lines_count": lines_param,
            "search": search,
        }
    )


@logs_bp.get("/<path:filename>/content")
def download_log(filename: str):
    """Download a log file."""
    bench_root = ApiRequest.get_bench_root()
    try:
        with LogProvider(bench_root).open_file(filename) as handle:
            data = handle.read()
    except ValueError:
        return error_response("invalid_log", "Invalid log filename.", 422)
    except FileNotFoundError:
        return error_response("log_not_found", "Log file was not found.", 404)

    return Response(
        data,
        mimetype="text/plain",
        headers={"Content-Disposition": f'attachment; filename="{filename.replace("/", "-")}"'},
    )


@logs_bp.get("/<path:filename>/events")
def stream_log(filename: str):
    """Stream new lines of a log file."""
    bench_root = ApiRequest.get_bench_root()
    provider = LogProvider(bench_root)

    def generate():
        """Yield each new line as an event, with heartbeats."""
        try:
            for line in provider.follow_file(filename, should_stop=is_draining):
                if isinstance(line, Pause):
                    yield line
                    continue
                if line is None:
                    yield ": heartbeat\n\n"
                    continue
                yield f"data: {json.dumps({'line': line})}\n\n"
        except ValueError as error:
            yield f"data: {json.dumps({'error': str(error)})}\n\n"
        except FileNotFoundError:
            yield f"data: {json.dumps({'error': 'Log file was not found.'})}\n\n"

    return event_stream(generate())
