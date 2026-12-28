import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from pilot.core.app import RevisionPin
from pilot.core.bench.migration.store import MigrationStore
from pilot.exceptions import MigrationConflictError, TaskConflictError
from pilot.integrations.marketplace import Marketplace
from pilot.internal.atomic_file import exclusive_file_lock
from pilot.internal.tasks.store import TaskStore


@pytest.fixture
def store(tmp_path: Path) -> MigrationStore:
    bench = MagicMock()
    bench.path = tmp_path
    bench.sites.return_value = []
    return MigrationStore(bench)


def test_create_holds_the_create_lock_while_it_checks_for_an_unresolved_migration(
    store: MigrationStore,
) -> None:
    checking, release = threading.Event(), threading.Event()
    original_current = store.current

    def slow_current():
        checking.set()
        release.wait(5)
        return original_current()

    store.current = slow_current
    creator = threading.Thread(target=store.create_site_migrate, args=("site1.localhost",))
    creator.start()
    checking.wait(5)

    with pytest.raises(BlockingIOError), exclusive_file_lock(store.root / "create", blocking=False):
        pass

    release.set()
    creator.join(5)


def test_begin_keeps_progress_the_first_task_saved(store: MigrationStore) -> None:
    app = MagicMock(is_linked=False, installed_hash="1111111")
    app.config.name = "hrms"
    app.config.repo = ""
    app.update_target.return_value = RevisionPin(kind="commit", ref="2222222")
    app.has_migrate_changes.return_value = False
    store.bench.apps.return_value = [app]
    with patch.object(Marketplace, "registry", return_value=[]):
        operation = store.create_update({"hrms"})
    enqueue_next = operation.enqueue_next

    def enqueue_and_let_the_task_advance(**kwargs):
        task_id = enqueue_next(**kwargs)
        worker_copy = store.get(operation.id)
        worker_copy.diagnosis = {"message": "saved by the task"}
        store.save(worker_copy)
        return task_id

    operation.enqueue_next = enqueue_and_let_the_task_advance
    with patch("pilot.tasks.update.UpdateTask.queue", return_value="task-1"):
        operation.begin()

    saved = store.get(operation.id)
    assert saved.diagnosis == {"message": "saved by the task"}
    assert saved.root_task_id == "task-1"


def test_create_update_refuses_before_it_captures_revisions(store: MigrationStore) -> None:
    store.create_site_migrate("site1.localhost")
    app = MagicMock(is_linked=False)
    app.config.name = "hrms"
    store.bench.apps.return_value = [app]

    with pytest.raises(MigrationConflictError):
        store.create_update({"hrms"})

    app.update_target.assert_not_called()


def test_create_update_refuses_while_a_task_holds_bench_update(store: MigrationStore) -> None:
    TaskStore(store.bench.path).create_queued(
        {
            "task_id": "20260101-000000-abcdef",
            "command": "switch-branch",
            "args": {},
            "queued_at": "2026-01-01T00:00:00+00:00",
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
        },
        resource_key="bench:update",
    )

    with pytest.raises(TaskConflictError):
        store.create_update()
    store.bench.apps.assert_not_called()
