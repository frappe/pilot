from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from pilot.internal.tasks.models import TaskStatus
from pilot.internal.tasks.process import TaskProcess
from pilot.internal.tasks.runner import TaskRunner
from pilot.internal.tasks.store import TaskStore
from tests.pilot.managers.task.task_queue_host import TASKS, task_metadata
from tests.pilot.managers.task.test_task_queue_model import TaskQueueMachine


@pytest.mark.xfail(
    strict=True, reason="Callbacks are at least once: a replay follows a wrapper death before cleanup."
)
def test_callback_runs_once_when_wrapper_dies_before_cleanup() -> None:
    machine = TaskQueueMachine()
    machine.start(shared=True)
    try:
        task = TASKS[0]
        start_command(machine, task)
        machine.command_exits(task, True)
        machine.finalize_task(task)
        machine.callback_handler(task)
        machine.wrapper_crash(task)
        machine.wait_for_task()
        machine.reconcile()
        assert machine.host.callback_runs[task] == ["on_success"]
    finally:
        machine.teardown()


def test_killed_queued_task_drops_secrets_when_kill_stops_early(tmp_path: Path) -> None:
    store = TaskStore(tmp_path)
    task = TASKS[0]
    store.create_queued(task_metadata(tmp_path, task), {"secrets.json": "{}"})
    with (
        mock.patch.object(TaskStore, "remove_private_files", side_effect=OSError("request stopped")),
        pytest.raises(OSError),
    ):
        TaskRunner(tmp_path, {}, {}).kill(task)
    TaskProcess(tmp_path).reconcile()
    assert store.read_status(task) == TaskStatus.KILLED
    assert not (store.task_dir(task) / "secrets.json").exists()


def test_kill_ends_killed_when_the_wrapper_finishes_on_sigterm() -> None:
    machine = TaskQueueMachine()
    machine.start(shared=True)
    try:
        start_command(machine, TASKS[0])
        machine.kill(TASKS[0], wrapper_finishes_on_term=True)
        machine.accepted_kill_ends_killed()
    finally:
        machine.teardown()


def test_process_record_alone_holds_the_resource() -> None:
    machine = TaskQueueMachine()
    machine.start(shared=True)
    try:
        start_command(machine, TASKS[0], has_callbacks=False)
        machine.command_exits(TASKS[0], True)
        machine.finalize_task(TASKS[0])
        machine.create_queued(TASKS[1], has_callbacks=False)
        machine.resource_exclusive()
    finally:
        machine.teardown()


def test_callback_waits_for_the_unknown_grace_then_runs_once() -> None:
    machine = TaskQueueMachine()
    machine.start(shared=True)
    try:
        task = TASKS[0]
        machine.create_queued(task)
        machine.host.blind = True
        machine.kill(task, wrapper_finishes_on_term=False)
        machine.reconcile()
        machine.reconcile()
        assert machine.host.callback_runs.get(task, []) == []
        machine.unknown_grace_expires()
        machine.reconcile()
        machine.reconcile()
        assert machine.host.callback_runs[task] == ["on_cancel"]
    finally:
        machine.teardown()


def test_running_task_blocks_the_queue_when_interrupt_cannot_inspect() -> None:
    machine = TaskQueueMachine()
    machine.start(shared=False)
    try:
        start_command(machine, TASKS[0], has_callbacks=False)
        machine.create_queued(TASKS[1], has_callbacks=False)
        machine.worker_crash()
        machine.host.blind = True
        machine.reconcile()
        machine.unknown_grace_expires()
        machine.reconcile()
        assert not machine.queue_is_clear
        assert machine.status(TASKS[0]) == TaskStatus.RUNNING
        assert machine.status(TASKS[1]) == TaskStatus.QUEUED
    finally:
        machine.teardown()


def start_command(machine: TaskQueueMachine, task: str, has_callbacks: bool = True) -> None:
    """Drive one task from submit to a running command."""
    machine.create_queued(task, has_callbacks)
    machine.reconcile()
    machine.claim_next()
    machine.start_process()
    machine.write_process()
    machine.signal_ready()
    machine.wrapper_reads_status(task)
