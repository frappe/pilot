from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from quart import current_app, g, request
from werkzeug.datastructures import MultiDict

from admin.backend.api.body import BodyReader
from admin.backend.api.errors import ApiProblem
from admin.backend.api.responses import accepted_task_response

if TYPE_CHECKING:
    from pilot.core.bench import Bench


class ApiRequest:
    """The current Admin API request: the bench it acts on, its JSON body and its idempotency key."""

    @staticmethod
    def get_bench_root() -> Path:
        """The directory of the bench this Admin serves."""
        return Path(current_app.config["BENCH_ROOT"])

    @classmethod
    def get_bench(cls) -> Bench:
        """The bench this Admin serves."""
        from pilot.core.bench import Bench

        return Bench(cls.get_bench_root())

    @staticmethod
    def read_json() -> Any:
        """The JSON body, or None. A sync view reads it once, on its own thread."""
        if "json_body" not in g:
            g.json_body = BodyReader().read_json()
        return g.json_body

    @staticmethod
    def read_form() -> tuple[MultiDict, MultiDict]:
        """The fields and files of a form body. A sync view reads them once, on its own thread."""
        if "form" not in g:
            g.form = BodyReader().read_form()
        return g.form

    @classmethod
    def get_json_body(cls) -> dict:
        """The JSON object body; raise a 400 malformed_request problem for anything else."""
        data = cls.read_json()
        if not isinstance(data, dict):
            raise ApiProblem("malformed_request", "Expected a JSON object.", 400)
        return data

    @staticmethod
    def get_idempotency_key() -> str | None:
        """The Idempotency-Key header, which makes a retried queue request return the first task."""
        return request.headers.get("Idempotency-Key")

    @classmethod
    def queue_task(cls, task_class: Any, bench: Bench, *args: Any, **kwargs: Any):
        """Queue the task with this request's idempotency key and answer 202 with the task."""
        task_id = task_class.queue(bench, *args, idempotency_key=cls.get_idempotency_key(), **kwargs)
        return accepted_task_response(bench.path, task_id)
