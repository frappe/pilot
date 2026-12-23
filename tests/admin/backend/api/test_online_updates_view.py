"""Tests for /api/v1/online-updates."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from pilot.core.bench.online_update_record import FILE_NAME, OnlineUpdateRecord, UpdatePhase
from tests.admin.backend.api.test_cli_updates_view import _client

URL = "/api/v1/online-updates"


@pytest.fixture(autouse=True)
def worker():
    with patch("pilot.internal.tasks.worker.task_workers.wake", return_value=True):
        yield


def _save_record(bench_root: Path, phase: UpdatePhase) -> None:
    OnlineUpdateRecord(bench_root / FILE_NAME, release="r1", phase=phase).save()


def _get_task_args(bench_root: Path, task_id: str) -> dict:
    return json.loads((bench_root / "tasks" / task_id / "meta.json").read_text())["args"]


def test_an_update_is_queued_with_its_options(tmp_path: Path) -> None:
    client = _client(tmp_path)

    response = client.post(URL, json={"watch": 5, "force": True})

    body = response.get_json()
    assert response.status_code == 202
    assert body["command"] == "online-update"
    assert _get_task_args(tmp_path, body["task_id"]) == {"watch": 5, "force": True}


@pytest.mark.parametrize("watch", [0, -1, 3601, "60", True, None])
def test_a_wrong_watch_time_is_refused(tmp_path: Path, watch) -> None:
    response = _client(tmp_path).post(URL, json={"watch": watch})

    assert response.status_code == 422
    assert not (tmp_path / "tasks").exists()


def test_an_interrupted_update_can_only_be_recovered(tmp_path: Path) -> None:
    client = _client(tmp_path)
    _save_record(tmp_path, UpdatePhase.UPDATING)

    refused = client.post(URL)
    assert (refused.status_code, refused.get_json()["error"]["code"]) == (409, "task_conflict")

    response = client.post(f"{URL}/actions/recover")
    assert response.status_code == 202
    assert _get_task_args(tmp_path, response.get_json()["task_id"]) == {"recover": True}


def test_there_is_nothing_to_recover_without_an_update(tmp_path: Path) -> None:
    response = _client(tmp_path).post(f"{URL}/actions/recover")

    assert (response.status_code, response.get_json()["error"]["code"]) == (409, "nothing_to_recover")


@pytest.mark.parametrize(("phase", "is_blocking"), [("switching", True), ("unfinished", False)])
def test_the_current_update_shows_its_phase(tmp_path: Path, phase: str, is_blocking: bool) -> None:
    client = _client(tmp_path)
    assert client.get(f"{URL}/current").get_json() is None

    _save_record(tmp_path, UpdatePhase(phase))

    assert client.get(f"{URL}/current").get_json() == {"phase": phase, "is_blocking": is_blocking}
