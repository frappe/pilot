from __future__ import annotations

import pytest

from admin.backend import draining


def test_start_draining_tells_the_event_streams_to_end(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(draining, "_draining", draining.threading.Event())

    assert not draining.is_draining()
    draining.start_draining()
    assert draining.is_draining()
