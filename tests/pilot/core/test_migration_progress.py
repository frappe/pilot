"""Tests for pilot.core.bench.migration.progress - a migration seen as one task."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from pilot.core.bench.migration.operation import AppRevision, MigrationOperation, SiteProgress
from pilot.core.bench.migration.progress import MigrationProgress
from pilot.core.bench.migration.state import get_state


def _operation(tmp_path: Path, state: str, **fields) -> MigrationOperation:
    operation = MigrationOperation(
        id="update-1",
        kind="update",
        state=get_state(state),
        created_at="2026-01-01T00:00:00+00:00",
        started_at=None,
        finished_at=None,
        apps=[AppRevision(name="crm", sha="old")],
        apps_filter=["crm"],
        sites=[SiteProgress(name="site1.localhost", backup_status="backed_up")],
        **fields,
    )
    operation.bench = MagicMock(path=tmp_path)
    return operation


def _statuses(progress: MigrationProgress) -> dict[str, str]:
    return {step["key"]: step["status"] for step in progress.steps}


def test_a_running_migrate_shows_the_earlier_steps_done_and_its_activity(tmp_path: Path) -> None:
    operation = _operation(
        tmp_path, "migrating", apps_updated=True, chain=[{"command": "migrate", "task_id": "t-3"}]
    )
    reader = MagicMock()
    reader.get_progress.return_value = {"activity": "Updating DocTypes for crm", "percent": 62}

    with patch("pilot.core.bench.migration.progress.TaskReader", return_value=reader):
        data = MigrationProgress(operation).as_task_data()

    assert (data["status"], data["exit_code"], data["error"]) == ("running", None, None)
    assert (data["activity"], data["percent"]) == ("Updating DocTypes for crm", 62)
    assert [(step["key"], step["status"]) for step in data["steps"]] == [
        ("backing_up", "done"),
        ("updating", "done"),
        ("migrating", "running"),
        ("restarting_services", "pending"),
    ]
    reader.read_task.assert_called_once_with("t-3")


def test_the_restart_runs_once_every_site_migrated(tmp_path: Path) -> None:
    operation = _operation(tmp_path, "migrating", apps_updated=True)
    operation.sites[0].migration_status = "success"

    statuses = _statuses(MigrationProgress(operation))

    assert (statuses["migrating"], statuses["restarting_services"]) == ("done", "running")


def test_a_failed_phase_reports_its_step_and_the_diagnosis(tmp_path: Path) -> None:
    operation = _operation(
        tmp_path,
        "needs_attention",
        return_state="migrating",
        diagnosis={"phase": "migrating", "message": "Field crm_status not found"},
    )

    data = MigrationProgress(operation).as_task_data()

    assert (data["status"], data["exit_code"], data["error"]) == ("failed", 1, "Field crm_status not found")
    assert _statuses(MigrationProgress(operation))["migrating"] == "failed"


@pytest.mark.parametrize(
    ("state", "status"), [("completed", "success"), ("dismissed", "failed"), ("stopped", "failed")]
)
def test_an_ended_migration_is_never_reported_as_running(tmp_path: Path, state: str, status: str) -> None:
    data = MigrationProgress(_operation(tmp_path, state)).as_task_data()

    assert data["status"] == status


def test_an_update_that_rolls_back_reads_as_failed_on_its_step(tmp_path: Path) -> None:
    operation = _operation(
        tmp_path, "reverting_apps", return_state="updating", diagnosis={"message": "Could not build crm"}
    )

    progress = MigrationProgress(operation)

    assert (progress.status, progress.error) == (("failed", 1), "Could not build crm")
    assert _statuses(progress)["updating"] == "failed"


def test_a_restored_update_without_a_diagnosis_still_says_what_happened(tmp_path: Path) -> None:
    error = MigrationProgress(_operation(tmp_path, "reverted")).error

    assert error == "The update did not finish. The site was restored to its earlier state."


def test_a_failed_restart_marks_the_restart_step(tmp_path: Path) -> None:
    operation = _operation(tmp_path, "needs_attention", return_state="migrating", apps_updated=True)
    operation.sites[0].migration_status = "success"

    statuses = _statuses(MigrationProgress(operation))

    assert (statuses["migrating"], statuses["restarting_services"]) == ("done", "failed")


def test_a_migration_without_safeguards_has_no_backup_step(tmp_path: Path) -> None:
    operation = _operation(tmp_path, "updating", safeguards_disabled=True)

    assert _statuses(MigrationProgress(operation)) == {
        "updating": "running",
        "migrating": "pending",
        "restarting_services": "pending",
    }
