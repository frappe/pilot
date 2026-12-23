"""Tests that an online update starts only when the server has room for a second copy of the bench."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from pilot.core.bench import Bench
from pilot.core.bench import update_room as room_module
from pilot.core.bench.online_update import OnlineUpdate
from pilot.core.bench.update_room import NoRoomError, UpdateRoom
from pilot.exceptions import InsufficientDiskSpaceError
from pilot.managers.processes.definitions import ProcessState
from pilot.managers.standby import Standby
from tests.pilot.managers.test_managers_extra import make_bench

GB = 1024**3


@pytest.fixture
def backups() -> MagicMock:
    return MagicMock(is_streaming_supported=False, estimated_database_size=2 * GB)


@pytest.fixture
def room(tmp_path: Path, monkeypatch, backups: MagicMock) -> UpdateRoom:
    """A bench on a server with room for everything: a 1 GB copy, 1 GB of build output and a 2 GB backup."""
    monkeypatch.setattr(Bench, "sites", lambda self: [SimpleNamespace(backups=backups)])
    monkeypatch.setattr(Standby, "estimated_size", GB)
    monkeypatch.setattr(UpdateRoom, "copy_memory_mb", 500)
    monkeypatch.setattr(room_module, "BUILD_SWAP_HELPER", tmp_path / "no-helper")
    set_server(monkeypatch, disk_gb=5, memory_mb=3600, load=0)
    return UpdateRoom(Standby(make_bench(tmp_path)))


def set_server(
    monkeypatch,
    disk_gb: float | None = None,
    memory_mb: int | None = None,
    swap_mb: int = 0,
    load: float | None = None,
) -> None:
    if disk_gb is not None:
        monkeypatch.setattr("shutil.disk_usage", lambda path: SimpleNamespace(free=int(disk_gb * GB)))
    if memory_mb is not None:
        monkeypatch.setattr(room_module, "available_memory_mb", lambda: memory_mb)
    monkeypatch.setattr(room_module, "free_swap_mb", lambda: swap_mb)
    if load is not None:
        monkeypatch.setattr("pilot.managers.platform.HostPlatform.available_cpu_count", 4)
        monkeypatch.setattr(os, "getloadavg", lambda: (99.0, load, 0.0))


def test_the_disk_has_to_hold_the_copy_the_build_and_the_local_backups(
    room: UpdateRoom, backups: MagicMock, monkeypatch
) -> None:
    room.ensure_disk_space()

    set_server(monkeypatch, disk_gb=4)
    with pytest.raises(InsufficientDiskSpaceError):
        room.ensure_disk_space()

    backups.is_streaming_supported = True
    room.ensure_disk_space()


def test_memory_has_to_hold_the_copy_and_the_build(room: UpdateRoom, monkeypatch, tmp_path: Path) -> None:
    room.ensure_memory()

    set_server(monkeypatch, memory_mb=3500)
    with pytest.raises(NoRoomError, match="about 3572 MB, and 3500 MB is free"):
        room.ensure_memory()

    set_server(monkeypatch, memory_mb=3500, swap_mb=100)
    room.ensure_memory()

    set_server(monkeypatch, memory_mb=1600)
    (tmp_path / "no-helper").touch()  # Pilot adds swap while a build runs
    room.ensure_memory()


def test_an_operator_who_caps_the_build_needs_less_memory(room: UpdateRoom, monkeypatch) -> None:
    set_server(monkeypatch, memory_mb=1600)
    room.bench.config.build.memory_limit_mb = 1000

    room.ensure_memory()


def test_a_server_that_was_busy_for_minutes_is_refused(room: UpdateRoom, monkeypatch) -> None:
    set_server(monkeypatch, load=8)
    room.ensure_not_busy()

    set_server(monkeypatch, load=8.1)
    with pytest.raises(NoRoomError, match=r"load of 8\.1 on 4 CPUs"):
        room.ensure_not_busy()


def test_force_skips_memory_and_load_but_never_the_disk(room: UpdateRoom, monkeypatch) -> None:
    set_server(monkeypatch, memory_mb=100, load=50)
    update = OnlineUpdate(room.bench)
    with pytest.raises(NoRoomError):
        update.ensure_room()

    update.is_forced = True
    update.ensure_room()

    set_server(monkeypatch, disk_gb=1)
    with pytest.raises(InsufficientDiskSpaceError):
        update.ensure_room()


def test_the_copy_needs_what_every_process_of_the_web_and_worker_units_holds(
    tmp_path: Path, monkeypatch
) -> None:
    standby = Standby(make_bench(tmp_path))
    states = {"web": ProcessState("active (running)", os.getpid()), "worker": ProcessState("inactive (dead)")}
    monkeypatch.setattr(standby.manager, "get_process_states", lambda definitions: states)
    room = UpdateRoom(standby)
    room.cgroup_root = tmp_path / "cgroup"
    assert room.copy_memory_mb == 0  # no memory accounting, or the process just ended

    group = Path(f"/proc/{os.getpid()}/cgroup").read_text().strip().rpartition("::/")[2]
    (room.cgroup_root / group).mkdir(parents=True)
    (room.cgroup_root / group / "memory.stat").write_text(f"anon {300 * 1024**2}\nfile {GB}\n")
    assert room.copy_memory_mb == 300
