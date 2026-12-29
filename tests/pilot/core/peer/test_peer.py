from __future__ import annotations

from dataclasses import dataclass, field, make_dataclass
from enum import Enum
from pathlib import Path
from typing import Annotated

import pytest

from pilot.core.peer import LocalPeer
from pilot.core.peer.action import Action, ActionRegistry, NoRequest, UnknownActionError
from pilot.core.peer.wire import InvalidRequestError, Pattern, Range

DatabaseName = Annotated[str, Pattern(r"[A-Za-z0-9_]+", 64)]


class Kind(Enum):
    QUERY = "query"
    CONNECTION = "connection"


@dataclass(frozen=True)
class Kill:
    connection_id: Annotated[int, Range(1, 1000)]
    kind: Kind
    database: DatabaseName | None
    is_forced: bool


@dataclass
class Table:
    name: str
    rows: int


@dataclass
class Index:
    name: str
    columns: str


@dataclass
class Report:
    title: str
    share: float
    path: str | None
    items: list[Table | Index] = field(default_factory=list)
    sizes: dict[str, int] = field(default_factory=dict)


KILL = Action[Kill, None](name="database.kill_session", request=Kill, response=None)
REPORT = Action[NoRequest, Report](name="database.get_report", request=NoRequest, response=Report)
RESTART = Action[NoRequest, bool](
    name="database.restart", request=NoRequest, response=bool, progress=("restart_started",)
)


def make_peer(**handlers) -> LocalPeer:
    registry = ActionRegistry()
    actions = {"kill": KILL, "report": REPORT, "restart": RESTART}
    for name, handler in handlers.items():
        registry.register(actions[name], handler)
    return LocalPeer(registry)


@pytest.mark.parametrize("field_type", [str, int, float, Path, bytes, list[str], dict[str, str], object])
def test_request_type_refuses_an_unbounded_field(field_type):
    Unbounded = make_dataclass("Unbounded", [("value", field_type)], frozen=True)

    with pytest.raises(TypeError, match="not a request field type"):
        Action[Unbounded, None](name="database.unbounded", request=Unbounded, response=None)


@pytest.mark.parametrize(
    "name", ["restart", "Database.restart", "database.restart.now", "database/restart", ""]
)
def test_action_name_must_be_group_and_operation(name):
    with pytest.raises(ValueError, match="not an action name"):
        Action[NoRequest, None](name=name, request=NoRequest, response=None)


def test_handler_receives_the_parsed_request():
    received = []
    peer = make_peer(kill=received.append)

    assert peer.call(KILL, Kill(connection_id=7, kind=Kind.QUERY, database=None, is_forced=True)) is None
    assert received == [Kill(connection_id=7, kind=Kind.QUERY, database=None, is_forced=True)]


@pytest.mark.parametrize(
    "request_fields",
    [
        {"connection_id": 0},
        {"connection_id": 1001},
        {"connection_id": True},
        {"connection_id": "7"},
        {"connection_id": 7.0},
        {"kind": "shutdown"},
        {"database": "site; DROP DATABASE mysql"},
        {"database": "a" * 65},
        {"database": ""},
        {"is_forced": 1},
    ],
)
def test_invalid_request_value_never_reaches_the_handler(request_fields):
    def handler(request):
        raise AssertionError("the handler ran")

    registry = ActionRegistry()
    registry.register(KILL, handler)
    payload = {
        "connection_id": 7,
        "kind": "query",
        "database": "site_1",
        "is_forced": False,
        **request_fields,
    }

    with pytest.raises(InvalidRequestError):
        registry.dispatch(KILL.name, payload)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {"connection_id": 7, "kind": "query", "database": None},
        {"connection_id": 7, "kind": "query", "database": None, "is_forced": False, "command": "id"},
    ],
)
def test_request_must_have_exactly_its_fields(payload):
    registry = ActionRegistry()
    registry.register(KILL, lambda request: None)

    with pytest.raises(InvalidRequestError, match="exactly these fields"):
        registry.dispatch(KILL.name, payload)


def test_response_arrives_as_its_own_type():
    report = Report(
        title="Sizes",
        share=1,
        path=None,
        items=[Table(name="tabUser", rows=3), Index(name="modified", columns="modified")],
        sizes={"site_1": 4096},
    )
    peer = make_peer(report=lambda request: report)

    assert peer.call(REPORT, NoRequest()) == report


def test_response_that_has_no_json_form_is_refused():
    peer = make_peer(report=lambda request: Report(title="x", share=0.5, path=Path("/etc/passwd")))  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="cannot cross a peer boundary"):
        peer.call(REPORT, NoRequest())


def test_newer_response_field_is_dropped():
    registry = ActionRegistry()
    registry.register(REPORT, lambda request: {"title": "x", "share": 0.5, "path": None, "added_later": 1})

    assert LocalPeer(registry).call(REPORT, NoRequest()) == Report(title="x", share=0.5, path=None)


def test_unknown_action_is_refused():
    with pytest.raises(UnknownActionError, match=r"database\.kill_session"):
        ActionRegistry().dispatch(KILL.name, {})


def test_capabilities_are_the_served_actions():
    assert make_peer(kill=lambda request: None).capabilities == frozenset({"database.kill_session"})


def test_action_has_one_handler():
    registry = ActionRegistry()
    registry.register(KILL, lambda request: None)

    with pytest.raises(ValueError, match="already has a handler"):
        registry.register(KILL, lambda request: None)


def test_declared_progress_reaches_the_caller():
    def restart(request, report):
        report("restart_started")
        return True

    seen = []

    assert make_peer(restart=restart).call(RESTART, NoRequest(), on_progress=seen.append) is True
    assert seen == ["restart_started"]


def test_undeclared_progress_is_refused():
    def restart(request, report):
        report("shell_opened")

    with pytest.raises(ValueError, match="does not report 'shell_opened'"):
        make_peer(restart=restart).call(RESTART, NoRequest())


def test_handler_error_reaches_the_caller_unchanged():
    def kill(request):
        raise PermissionError("not your session")

    with pytest.raises(PermissionError, match="not your session"):
        make_peer(kill=kill).call(
            KILL, Kill(connection_id=7, kind=Kind.QUERY, database=None, is_forced=False)
        )
