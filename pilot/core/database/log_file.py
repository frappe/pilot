from __future__ import annotations

import os
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pilot.exceptions import DatabaseError

if TYPE_CHECKING:
    from pilot.core.agent.roles.database.client import DatabaseAgentClient


class LogFile:
    """A database server file on this host, read from its end."""

    def __init__(self, path: Path) -> None:
        self.path = path

    @property
    def is_readable(self) -> bool:
        """Whether the file exists and this user can read it."""
        return self.path.is_file() and os.access(self.path, os.R_OK)

    def read_tail(self, size: int) -> str:
        """The last `size` bytes as text."""
        with self.path.open("rb") as log:
            end = log.seek(0, 2)
            log.seek(max(0, end - size))
            return log.read().decode("utf-8", errors="replace")

    @property
    def size_bytes(self) -> int:
        """The file size, or 0 when it cannot be read."""
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    @property
    def modified_ms(self) -> int | None:
        """The modification time in epoch milliseconds, or None when it cannot be read."""
        try:
            return int(self.path.stat().st_mtime * 1000)
        except OSError:
            return None


class RemoteLogFile(LogFile):
    """A database server file on the database VM, read through the Pilot agent. One object asks the agent for
    the file's state once."""

    def __init__(self, path: Path, agent: DatabaseAgentClient) -> None:
        super().__init__(path)
        self.agent = agent

    @cached_property
    def state(self) -> dict[str, Any]:
        """Whether the file exists, its size and its modification time, as the agent reports them."""
        return self.agent.get_file(str(self.path))

    @property
    def is_readable(self) -> bool:
        """Whether the file exists on the database VM."""
        return self.state["exists"]

    def read_tail(self, size: int) -> str:
        """The last `size` bytes as text."""
        return self.agent.get_file(str(self.path), tail_bytes=size)["text"]

    @property
    def size_bytes(self) -> int:
        """The file size, or 0 when it cannot be read."""
        try:
            return self.state["size_bytes"]
        except DatabaseError:
            return 0

    @property
    def modified_ms(self) -> int | None:
        """The modification time, or None when the agent cannot be asked or does not report it."""
        try:
            return self.state.get("modified_ms")
        except DatabaseError:
            return None
