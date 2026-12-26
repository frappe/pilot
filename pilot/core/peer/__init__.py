from __future__ import annotations

import json
from typing import Protocol

from pilot.core.peer.action import Action, ActionRegistry, ProgressReporter, Request, Response
from pilot.core.peer.wire import decode, encode


class Peer(Protocol):
    """A Pilot that runs named actions: this one, or one on another host."""

    @property
    def capabilities(self) -> frozenset[str]:
        """The names of the actions the peer serves."""
        ...

    def call(
        self,
        action: Action[Request, Response],
        request: Request,
        on_progress: ProgressReporter | None = None,
    ) -> Response:
        """Run the action and return its response."""
        ...


class LocalPeer:
    """This Pilot as a peer. A request and its response take the same JSON path as they do
    between two hosts, so an action that works here has a form that crosses the network."""

    def __init__(self, registry: ActionRegistry) -> None:
        self.registry = registry

    @property
    def capabilities(self) -> frozenset[str]:
        return self.registry.names

    def call(
        self,
        action: Action[Request, Response],
        request: Request,
        on_progress: ProgressReporter | None = None,
    ) -> Response:
        payload = json.loads(json.dumps(encode(request)))
        response = self.registry.dispatch(action.name, payload, on_progress)
        return decode(action.response, json.loads(json.dumps(response)))
