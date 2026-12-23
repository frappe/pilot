import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest import mock

import pytest

from pilot.managers.processes.spawned import PidFile


@pytest.fixture(autouse=True)
def _stop_marketplace_stubs():
    """Undo patchers left running by tests/pilot/marketplace_registry.publish."""
    yield
    mock.patch.stopall()


@pytest.fixture
def start_process() -> Iterator[Callable[..., subprocess.Popen]]:
    """Starts processes, each in its own session, and ends them after the test."""
    processes: list[subprocess.Popen] = []

    def start(*command: str, pid_file: Path | None = None, **options: object) -> subprocess.Popen:
        process = subprocess.Popen(command or ("sleep", "60"), start_new_session=True, **options)  # type: ignore[call-overload]
        processes.append(process)
        if pid_file:
            PidFile(pid_file).write(process.pid)
        return process

    yield start
    for process in processes:
        process.kill()
        process.wait()
