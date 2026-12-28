from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pilot.exceptions import BenchError
from pilot.internal.validators import is_git_revision


@dataclass(frozen=True)
class RevisionPin:
    """A fixed app revision target: tag or commit, never a branch."""

    kind: Literal["tag", "commit"]
    ref: str

    def __post_init__(self) -> None:
        if not is_git_revision(self.ref):
            raise BenchError(f"Not a valid {self.kind}: {self.ref!r}")

    @classmethod
    def from_marketplace_release(cls, release: dict) -> "RevisionPin | None":
        """Build a commit pin from a registry release, or None when it advertises no commit."""
        commit = release.get("commit")
        return cls(kind="commit", ref=commit) if commit else None
