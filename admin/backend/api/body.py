from __future__ import annotations

from flask import Request

JSON_LIMIT = 8 * 1024 * 1024


class AdminRequest(Request):
    """A request whose JSON body is limited. Uploads keep the limit that nginx has for their route."""

    @property  # type: ignore[misc]
    def max_content_length(self) -> int | None:  # type: ignore[override]
        """The most bytes a body may have; a larger one answers 413."""
        limit = super().max_content_length
        if not self.is_json:
            return limit
        return JSON_LIMIT if limit is None else min(limit, JSON_LIMIT)
