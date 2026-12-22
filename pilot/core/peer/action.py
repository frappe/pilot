from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

from pilot.core.peer.wire import encode, get_request_parsers, parse_request

Request = TypeVar("Request")
Response = TypeVar("Response")
ProgressReporter = Callable[[str], None]

ACTION_NAME = re.compile(r"[a-z][a-z_]*\.[a-z][a-z_]*")


class UnknownActionError(LookupError):
    """An action the peer does not serve."""


@dataclass(frozen=True)
class NoRequest:
    """The request of an action that takes no parameters."""


@dataclass(frozen=True)
class Action(Generic[Request, Response]):
    """One named operation a Pilot does for another: its request type, its response type and the
    progress it reports while it runs. A request type holds only bounded field types, so an action
    cannot carry a command, a path or SQL."""

    name: str
    request: type[Request]
    response: Any
    progress: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not ACTION_NAME.fullmatch(self.name):
            raise ValueError(f"'{self.name}' is not an action name. Use the form 'group.operation'.")
        get_request_parsers(self.request)  # type: ignore[arg-type]


class ActionRegistry:
    """The actions one Pilot serves, each with the handler that runs it."""

    def __init__(self) -> None:
        self.handlers: dict[str, tuple[Action, Callable[..., Any]]] = {}

    def register(self, action: Action[Request, Response], handler: Callable[..., Response]) -> None:
        """Serve the action with the handler. A handler takes the request, and the progress
        reporter as well when its action reports progress."""
        if action.name in self.handlers:
            raise ValueError(f"The action '{action.name}' already has a handler.")
        self.handlers[action.name] = (action, handler)

    @property
    def names(self) -> frozenset[str]:
        return frozenset(self.handlers)

    def dispatch(self, name: str, payload: object, report: ProgressReporter | None = None) -> Any:
        """Run the named action on the JSON form of its request and return the JSON form of its response."""
        if name not in self.handlers:
            raise UnknownActionError(f"This Pilot does not serve the action '{name}'.")
        action, handler = self.handlers[name]
        request = parse_request(action.request, payload)
        if not action.progress:
            return encode(handler(request))
        return encode(handler(request, self.get_checked_reporter(action, report)))

    @staticmethod
    def get_checked_reporter(action: Action, report: ProgressReporter | None) -> ProgressReporter:
        """A reporter that passes on only the progress the action declares."""

        def checked(progress: str) -> None:
            if progress not in action.progress:
                raise ValueError(f"The action '{action.name}' does not report '{progress}'.")
            if report is not None:
                report(progress)

        return checked
