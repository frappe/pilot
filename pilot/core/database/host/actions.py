from __future__ import annotations

from dataclasses import dataclass

from pilot.core.peer.action import Action, NoRequest


@dataclass
class DatabaseStatus:
    is_ready: bool


GET_STATUS = Action[NoRequest, DatabaseStatus](
    name="database.get_status", request=NoRequest, response=DatabaseStatus
)
RESTART = Action[NoRequest, None](name="database.restart", request=NoRequest, response=None)
