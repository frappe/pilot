from __future__ import annotations

import json
import os
import secrets
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from pilot.exceptions import BenchError, CommandError
from pilot.internal.atomic_file import exclusive_file_lock
from pilot.internal.command import run_command
from pilot.managers.standby import Standby

if TYPE_CHECKING:
    from pilot.core.bench import Bench
    from pilot.core.site import Site


class MaintenanceRequiredError(BenchError):
    """The release cannot go online. The bench is back on the release it ran."""


class OnlineUpdate:
    """Updates the bench's apps while its sites keep serving.

    A standby copy of the running release serves the sites while the bench changes. Before the switch a
    failure puts the old revisions back. After it the sites stay on the new release, and `finish` can run
    again."""

    retries = 5
    retry_seconds = 5

    def __init__(self, bench: "Bench", on_progress: Callable[[str], None] = print) -> None:
        self.bench = bench
        self.report = on_progress
        self.standby = Standby(bench)
        self.release = secrets.token_hex(4)
        self.has_built = False
        self.revisions = {
            app.config.name: (app.config.branch, app.installed_hash)
            for app in bench.apps()
            if not app.is_linked
        }

    def run(self) -> None:
        """Update every app, or raise with the old release still serving."""
        with exclusive_file_lock(self.bench.path / "online-update", blocking=False):
            self.check_bench()
            self.report("Copying the running release to a standby...")
            self.standby.create()
            try:
                self.standby.take_over()
                self.report("The standby serves the sites.")
                self.update_code()
                self.back_up_sites()
                self.migrate_sites("expand")
            except BaseException:
                self.restore()
                raise
            self.report("Switching to the new release...")
            self.standby.hand_back()
            self.report("The new release serves the sites.")
            self.standby.remove()
            self.restart_other_processes()
            self.finish()

    def check_bench(self) -> None:
        """Raise when this bench cannot run a standby."""
        production = self.bench.config.production
        if not production.enabled or production.process_manager != "systemd":
            raise BenchError("An online update needs a production bench that runs under systemd.")
        if self.bench.migrations.current():
            raise BenchError("Finish the current update or migration first.")
        if not self.has_release_cache:
            raise BenchError("The running Framework is too old. Update it once with a maintenance update.")
        if not self.standby.manager.is_running():
            raise BenchError("Start the bench first.")
        self.ensure_disk_space()

    def ensure_disk_space(self) -> None:
        """Raise when the disk cannot hold the backups the update takes."""
        from pilot.core.site.backups import ensure_free_space

        needed = sum(
            site.backups.estimated_database_size
            for site in self.bench.sites()
            if not site.backups.is_streaming_supported
        )
        ensure_free_space(self.bench.path, needed, "the backups this update takes")

    @property
    def has_release_cache(self) -> bool:
        """Whether the running Framework keeps its hooks apart from the new release's in the shared Redis.
        An older one reads the new hooks at the switch and fails to import what they name."""
        path = self.bench.apps_path / "frappe" / "frappe" / "utils" / "redis_wrapper.py"
        return path.is_file() and "FRAPPE_RELEASE" in path.read_text()

    def update_code(self) -> None:
        """Move the apps to their new revisions. The plan runs before the build, which takes the longest."""
        self.bench._update_apps(None, self.report)
        self.bench._reinstall_apps(None, self.report)
        self.migrate_sites("plan")
        self.has_built = True
        self.bench._rebuild_assets(None, self.report)

    def back_up_sites(self) -> None:
        """Save every database before the update first changes one. The sites keep serving."""
        for site in self.bench.sites():
            started = time.monotonic()
            timestamp = site.backups.take_before_update(self.release_env)
            self.report(f"{site.config.name}: backup {timestamp} took {time.monotonic() - started:.1f} s")

    @property
    def release_env(self) -> dict[str, str]:
        """The environment for new code while the bench's old web process still runs. It gets a cache of its
        own for each attempt, as a second attempt may bring other code."""
        return {**os.environ, "FRAPPE_RELEASE": self.release}

    def migrate_sites(self, step: str) -> None:
        """Run one step on every site."""
        for site in self.bench.sites():
            started = time.monotonic()
            self.migrate_site(site, step)
            self.report(f"{site.config.name}: {step} took {time.monotonic() - started:.1f} s")

    def migrate_site(self, site: "Site", step: str) -> None:
        """Run one step on a site. A step that met a lock changed nothing it cannot repeat."""
        for _attempt in range(self.retries):
            result = self.run_step(site, step)
            if result["status"] == "done":
                return
            reasons = "\n".join(f"  {reason}" for reason in result["reasons"])
            if result["status"] == "maintenance":
                raise MaintenanceRequiredError(f"{site.config.name} needs a maintenance update:\n{reasons}")
            self.report(f"{site.config.name}: busy, trying again.\n{reasons}")
            time.sleep(self.retry_seconds)
        raise BenchError(f"{site.config.name} stayed busy during {step}:\n{reasons}")

    def run_step(self, site: "Site", step: str) -> dict:
        """The step's result, which Frappe prints as JSON on the last line."""
        output = run_command(
            site._frappe_call("frappe", "--site", site.config.name, "online-migrate", step),
            cwd=self.bench.sites_path,
            env=None if step == "finish" else self.release_env,
            tee_output=True,
        )
        try:
            return json.loads(output.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError) as error:
            raise CommandError(f"online-migrate {step} failed for {site.config.name}") from error

    def restore(self) -> None:
        """Put the old revisions back and serve from the bench again."""
        self.report("Going back to the running release...")
        moved = [
            app
            for app in self.bench.apps()
            if app.config.name in self.revisions and app.installed_hash != self.revisions[app.config.name][1]
        ]
        for app in moved:
            app.return_to(*self.revisions[app.config.name])
        if moved:
            names = {app.config.name for app in moved}
            self.bench._reinstall_apps(names, self.report)
            if self.has_built:
                self.bench._rebuild_assets(names, self.report)
        if self.standby.upstream_server:
            self.standby.hand_back()
        self.standby.remove()

    def restart_other_processes(self) -> None:
        """Restart realtime when its code changed, and the processes apps declare."""
        manager = self.standby.manager
        definitions = manager.process_definitions
        realtime = manager._is_realtime_stale(definitions)
        stale = [pd for pd in definitions if pd.app is not None or (realtime and pd.name == "socketio")]
        if stale:
            manager.restart_processes(stale)
        self.bench.processes.save_realtime_folders()

    def finish(self) -> None:
        """Run what waited for the old release to stop. Safe to run again."""
        self.migrate_sites("finish")
