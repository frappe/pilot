from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from flask import Flask

from pilot.managers.task import TaskWorkerControl


def test_the_gunicorn_unit_of_an_older_pilot_still_starts_the_admin_and_its_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = Flask("admin")
    calls: list[tuple[str, Path]] = []
    monkeypatch.setenv("BENCH_ADMIN_ROOT", str(tmp_path))
    monkeypatch.setattr("admin.backend.app.create_app", lambda root: calls.append(("app", root)) or app)
    monkeypatch.setattr(
        "admin.backend.central_bootstrap.install_central_bootstrap_watcher",
        lambda application, root: calls.append(("central", root)),
    )
    monkeypatch.setattr(
        TaskWorkerControl, "start_background_worker", lambda self: calls.append(("worker", self._bench_root))
    )
    monkeypatch.delitem(sys.modules, "admin.backend.wsgi", raising=False)

    wsgi = importlib.import_module("admin.backend.wsgi")

    assert wsgi.application is app
    assert calls == [("app", tmp_path), ("central", tmp_path), ("worker", tmp_path)]
