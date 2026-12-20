from __future__ import annotations

import json
import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pilot.core.bench.migration.operation import AppRevision, MigrationOperation, SiteProgress
from pilot.core.bench.migration.state import get_state
from pilot.exceptions import BenchError, MigrationConflictError, MigrationNotFoundError
from pilot.internal.atomic_file import (
    atomic_write_private_text,
    exclusive_file_lock,
    replace_private_text_locked,
)
from pilot.internal.jsonl_log import utc_now
from pilot.internal.private_files import PrivateDirectory

if TYPE_CHECKING:
    from pilot.core.bench import Bench


FOLLOW_INTERVAL_SECONDS = 2


class MigrationStore:
    def __init__(self, bench: "Bench") -> None:
        self.bench = bench
        self.root = bench.path / "migrations"

    def create_update(
        self, apps_filter: set[str] | None = None, with_safeguards: bool = True
    ) -> MigrationOperation:
        """Sites are backed up and migrated only when some app's change needs a migrate. Linked
        checkouts get no saved revision: Pilot never moves their code, so a revert leaves them alone.
        Without safeguards no backup is taken first, so the update cannot be reverted."""
        selected = [app for app in self.bench.apps() if apps_filter is None or app.config.name in apps_filter]
        apps = [self._revision(app) for app in selected if not app.is_linked]
        is_migrating = any(revision.has_migrate_changes for revision in apps)
        sites = self.sites_for_apps({app.config.name for app in selected}) if is_migrating else []
        return self._create(
            "update",
            apps=apps,
            apps_filter=sorted(apps_filter) if apps_filter else None,
            sites=sites,
            safeguards_disabled=not with_safeguards,
        )

    def sites_for_apps(self, names: set[str]) -> list[str]:
        """Sites where at least one of `names` is installed, plus any site whose active-apps lookup came back empty (every real site has 'frappe', so empty means the lookup failed, not that nothing applies)."""
        result = []
        for site in self.bench.sites():
            active = set(site.active_apps())
            if not active or names & active:
                result.append(site.config.name)
        return result

    def _revision(self, app) -> AppRevision:
        """Snapshot an app's current + target revision so the update deploys that
        exact revision instead of whatever the marketplace/branch tip is by the
        time the update phase actually runs."""
        pin = app.update_target()
        return AppRevision(
            app.config.name,
            app.installed_hash,
            repository_url=app.config.repo,
            target_sha=pin.ref if pin else None,
            target_kind=pin.kind if pin else "commit",
            has_migrate_changes=pin is not None and app.has_migrate_changes(pin),
        )

    def create_site_migrate(
        self, *sites: str, with_safeguards: bool = True, switched_app: AppRevision | None = None
    ) -> MigrationOperation:
        """Without safeguards no backup is taken first, so the migration cannot be reverted.
        `switched_app` is an app whose code already changed: a revert returns it to its old revision."""
        apps = [switched_app] if switched_app else []
        apps_filter = [switched_app.name] if switched_app else None
        operation = self._create(
            "site_migrate",
            apps=apps,
            apps_filter=apps_filter,
            sites=list(sites),
            safeguards_disabled=not with_safeguards,
        )
        operation.apps_updated = bool(switched_app)
        self.save(operation)
        return operation

    def save(self, operation: MigrationOperation) -> None:
        """Save the operation as private JSON."""
        PrivateDirectory(self.root).create(parents=True)
        atomic_write_private_text(
            self.root / f"{operation.id}.json", json.dumps(operation.to_dict(), indent=2)
        )

    def record_action(self, operation_id: str, role: str, task_id: str) -> None:
        """Record against current state; the queued task may already have advanced it."""
        path = self.root / f"{operation_id}.json"
        with exclusive_file_lock(path):
            operation = self.get(operation_id)
            operation.task_ids[role] = task_id
            replace_private_text_locked(path, json.dumps(operation.to_dict(), indent=2))

    def get_for_chain_task(
        self, operation_id: str, task_id: str, command: str, args: dict
    ) -> MigrationOperation:
        """Wait for registration to avoid overwriting the chain entry, then record when the task started.
        Recover the entry if the queuing task stopped before registering it."""
        deadline = time.monotonic() + 30
        while True:
            operation = self.get(operation_id)
            if not task_id:
                return operation
            entry = next((entry for entry in operation.chain if entry["task_id"] == task_id), None)
            if entry is None and time.monotonic() >= deadline:
                entry = {"command": command, "task_id": task_id, **args}
                operation.chain.append(entry)
            if entry is not None:
                entry.setdefault("started_at", utc_now())
                self.save(operation)
                return operation
            time.sleep(0.2)

    def delete(self, operation_id: str) -> None:
        """Delete a saved operation."""
        (self.root / f"{operation_id}.json").unlink(missing_ok=True)
        self.withdraw_stop(operation_id)

    def request_stop(self, operation_id: str) -> None:
        """Mark the operation for a stop. A marker file, so a chain task saving its own copy cannot erase it."""
        PrivateDirectory(self.root).create(parents=True)
        atomic_write_private_text(self.root / f"{operation_id}.stop", datetime.now(UTC).isoformat())

    def withdraw_stop(self, operation_id: str) -> None:
        """Remove the stop mark."""
        (self.root / f"{operation_id}.stop").unlink(missing_ok=True)

    def is_stop_requested(self, operation_id: str) -> bool:
        """Whether a stop was requested for the operation."""
        return (self.root / f"{operation_id}.stop").exists()

    def get(self, operation_id: str) -> MigrationOperation:
        """The saved operation; raise when it does not exist or cannot be read."""
        path = self.root / f"{operation_id}.json"
        if not path.exists():
            raise MigrationNotFoundError(f"Migration operation not found: {operation_id}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return MigrationOperation.from_dict(data, self.bench, self)
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise BenchError(f"Could not load migration operation {path.name}: {error}") from error

    def get_all(self) -> list[MigrationOperation]:
        """Every saved operation, newest first."""
        if not self.root.exists():
            return []
        operations = [self.get(path.stem) for path in self.root.glob("*.json")]
        operations.sort(key=lambda operation: operation.id, reverse=True)
        return operations

    def follow(self, operation_id: str, on_progress: Callable[[str], None]) -> MigrationOperation:
        """Report each state change until the operation ends or waits for a decision."""
        label = ""
        while True:
            operation = self.get(operation_id)
            if operation.state.label != label:
                label = operation.state.label
                on_progress(label)
            if operation.is_resolved or self.is_waiting_for_decision(operation_id):
                return self.get(operation_id)
            time.sleep(FOLLOW_INTERVAL_SECONDS)

    def is_waiting_for_decision(self, operation_id: str) -> bool:
        """A failed app update passes through a failure state on its way to an automatic revert,
        so a pause counts only when it is still there one interval later."""
        if not self.get(operation_id).is_paused:
            return False
        time.sleep(FOLLOW_INTERVAL_SECONDS)
        return self.get(operation_id).is_paused

    def current(self) -> MigrationOperation | None:
        """The unresolved operation to surface globally; failures outrank active runs."""
        unresolved = [operation for operation in self.get_all() if not operation.is_resolved]
        failed = next((operation for operation in unresolved if operation.state.is_failure), None)
        return failed or next(iter(unresolved), None)

    def unresolved_for_site(self, site_name: str) -> list[MigrationOperation]:
        """The unresolved operations that include the site."""
        return [
            operation
            for operation in self.get_all()
            if not operation.is_resolved and any(site.name == site_name for site in operation.sites)
        ]

    def _create(
        self,
        kind: str,
        *,
        apps: list[AppRevision],
        apps_filter: list[str] | None,
        sites: list[str],
        safeguards_disabled: bool = False,
    ) -> MigrationOperation:
        """Create and save a new operation; raise when another one is unresolved."""
        current = self.current()
        if current is not None:
            raise MigrationConflictError(
                f"Migration {current.id} is still {current.state} - resolve it before starting another."
            )
        operation = MigrationOperation(
            id=self._new_id(),
            kind=kind,
            state=get_state("preparing"),
            created_at=datetime.now(UTC).isoformat(),
            started_at=None,
            finished_at=None,
            apps=apps,
            apps_filter=apps_filter,
            sites=[SiteProgress(name=name) for name in sites],
            safeguards_disabled=safeguards_disabled,
        )
        operation.bench = self.bench
        operation.store = self
        operation._save()
        return operation

    @staticmethod
    def _new_id() -> str:
        """A new operation ID from the time and a random suffix."""
        return datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)
