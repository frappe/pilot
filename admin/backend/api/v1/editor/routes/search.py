from __future__ import annotations

from quart import jsonify, request

from admin.backend.api.responses import error_response
from admin.backend.api.v1.editor import editor_bp, json_body, query_flag, with_workspace
from admin.backend.core.editor import search as search_service


@editor_bp.get("/search")
@with_workspace
def search_files(ws):
    """Search the files."""
    try:
        matches = search_service.search(
            ws.root,
            request.args.get("q", ""),
            query_flag("regex"),
            query_flag("word"),
            query_flag("case"),
            ws.search_exclusions,
        )
    except search_service.SearchUnavailable as error:
        return error_response("search_unavailable", str(error), 503)
    return jsonify(matches)


@editor_bp.post("/replace")
@with_workspace
def replace_files(ws):
    """Replace matches in the files."""
    body = json_body()
    if not body.get("query"):
        return error_response("bad_request", "Query is required.", 400)
    if not all(isinstance(body.get(key, ""), str) for key in ("query", "replace")):
        return error_response("bad_request", "Query and replacement must be text.", 400)
    try:
        changed = search_service.replace(
            ws,
            body["query"],
            body.get("replace", ""),
            bool(body.get("regex")),
            bool(body.get("case")),
            bool(body.get("word")),
            body.get("files", []),
        )
    except search_service.SearchUnavailable as error:
        return error_response("search_unavailable", str(error), 503)
    return jsonify({"changed": changed})
