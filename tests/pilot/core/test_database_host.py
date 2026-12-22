from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

from pilot.core.database.host import DatabaseHost, actions
from pilot.core.peer.action import Action


def defined_actions() -> set[str]:
    return {value.name for value in vars(actions).values() if isinstance(value, Action)}


def test_every_database_action_has_a_handler(tmp_path: Path) -> None:
    assert DatabaseHost.for_config(Mock(), tmp_path).peer.capabilities == defined_actions()


def test_every_database_action_is_in_the_database_group() -> None:
    assert all(name.startswith("database.") for name in defined_actions())
