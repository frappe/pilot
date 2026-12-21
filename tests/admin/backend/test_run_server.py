from __future__ import annotations

import sys
from pathlib import Path

import pytest

from admin.backend import run_server
from pilot.managers.task import TaskWorkerControl


def test_ctrl_c_ends_the_server_without_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def stop_on_ctrl_c(self, sockets=None) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(sys, "argv", ["run_server", "--bench-root", str(tmp_path)])
    monkeypatch.setattr(TaskWorkerControl, "start_background_worker", lambda self: None)
    monkeypatch.setattr(run_server.AdminServer, "run", stop_on_ctrl_c)

    run_server.serve(None)
