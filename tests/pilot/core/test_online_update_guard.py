"""Tests that nothing else changes a bench while an online update holds it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

import pytest

from pilot.commands import Command
from pilot.core.bench import Bench
from pilot.core.bench.online_update_record import FILE_NAME, OnlineUpdateRecord, UpdatePhase
from pilot.core.site import Site
from pilot.exceptions import OnlineUpdateActiveError
from pilot.tasks.install_app import InstallAppTask
from tests.pilot.managers.test_managers_extra import make_bench

ACTIONS: dict[str, Callable[[Bench], object]] = {
    "task": lambda bench: InstallAppTask.queue(bench, site="a.localhost", app="suite"),
    "migration": lambda bench: bench.migrations.create_site_migrate("a.localhost"),
    "production action": lambda bench: bench.run_production_action("restart"),
    "enable app": lambda bench: Site.enable_app(_site(bench), None),
    "disable app": lambda bench: Site.disable_app(_site(bench), None),
    "command": lambda bench: _Change(bench=bench).execute(),
}


def _site(bench: Bench) -> Site:
    return bench.site("a.localhost")


@dataclass(kw_only=True)
class _Change(Command):
    name = ""

    def run(self) -> None:
        raise AssertionError("ran during an online update")


@dataclass(kw_only=True)
class _Read(_Change):
    runs_during_online_update: ClassVar[bool] = True

    def run(self) -> None:
        self.bench.has_run = True


@pytest.fixture
def bench(tmp_path: Path) -> Bench:
    bench = make_bench(tmp_path)
    OnlineUpdateRecord(tmp_path / FILE_NAME, release="r1", phase=UpdatePhase.UPDATING).save()
    return bench


@pytest.mark.parametrize("name", ACTIONS)
def test_an_online_update_keeps_other_actions_out(bench: Bench, name: str) -> None:
    with pytest.raises(OnlineUpdateActiveError):
        ACTIONS[name](bench)

    assert not (bench.path / "tasks").exists()
    assert not (bench.path / "migrations").exists()


def test_a_command_that_only_reads_still_runs(bench: Bench) -> None:
    _Read(bench=bench).execute()

    assert bench.has_run
