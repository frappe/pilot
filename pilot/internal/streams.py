from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Pause:
    """A stream source has nothing new; its consumer waits this long before it asks again."""

    seconds: float
