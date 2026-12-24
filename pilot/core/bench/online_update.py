from __future__ import annotations

import contextlib
import json
import os
import secrets
import signal
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from pilot.core.bench.online_update_record import (
    FILE_NAME,
    OnlineUpdateRecord,
    UpdatePhase,
    online_update_lock,
)
from pilot.core.bench.release_check import ReleaseCheck
from pilot.core.bench.update_room import UpdateRoom
from pilot.exceptions import BenchError, CommandError
from pilot.internal.command import run_command
from pilot.managers.standby import Standby

if TYPE_CHECKING:
    from pilot.core.bench import Bench
    from pilot.core.bench.migration.operation import OnStep
    from pilot.core.site import Site


def _no_step(key: str, label: str) -> None:
    """Show no step."""


class MaintenanceRequiredError(BenchError):
    """The release cannot go online. The bench is back on the release it ran."""


class OnlineUpdate:
    """Updates the bench's apps while its sites keep serving.

    A standby copy of the running release serves the sites while the bench changes. The new
    release then serves under watch. Until that ends, a failure brings the old release back; after it the
    sites stay on the new one. `recover` does the same for an update that a crash or a reboot cut short."""

    retries = 5
    retry_seconds = 5
    # Every command the update starts inherits it, so `recover` can find those that outlived the update.
    marker = "PILOT_ONLINE_UPDATE"
    stop_seconds = 30
    watch_seconds = 60
    is_forced = False  # start even when memory is short or the server is busy

    def __init__(
        self, bench: "Bench", on_progress: Callable[[str], None] = print, on_step: "OnStep" = _no_step
    ) -> None:
        self.bench = bench
        self.report = on_progress
        self.start_step = on_step
        self.standby = Standby(bench)
        self.checker = ReleaseCheck(bench)
        self.record = OnlineUpdateRecord(bench.path / FILE_NAME, release=secrets.token_hex(4))

    def run(self) -> None:
        """Update every app, or raise with the old release still serving."""
        with online_update_lock(self.bench.path):
            self.start_step("check", "Checking the bench and the server")
            self.check_bench()
            self.start_record()
            try:
                self.prepare()
                self.switch()
            except BaseException:
                self.restore()
                raise
            self.complete()

    def recover(self) -> None:
        """Undo an interrupted update, or go on with it when it had begun to switch."""
        with online_update_lock(self.bench.path):
            record = OnlineUpdateRecord.load(self.bench.path)
            if record is None:
                raise BenchError("There is no online update to recover.")
            self.record = record
            self.start_step("recover", "Recovering the interrupted update")
            self.stop_leftover_commands()
            os.environ[self.marker] = record.release
            if record.phase in (UpdatePhase.COPYING, UpdatePhase.UPDATING):
                self.restore(is_interrupted=True)
                self.notify_recovered("The sites run on the release they had. Start the update again.")
                return
            if record.phase is UpdatePhase.SWITCHING:
                try:
                    self.switch()
                except BaseException:
                    self.restore()
                    raise
            self.complete()
            self.notify_recovered("The update is complete, and the sites run on the new release.")

    def check_bench(self) -> None:
        """Raise when this bench cannot run a standby."""
        production = self.bench.config.production
        if not production.enabled or production.process_manager != "systemd":
            raise BenchError("An online update needs a production bench that runs under systemd.")
        self.bench.ensure_no_online_update()
        if not self.has_release_cache:
            raise BenchError("The running Framework is too old. Update it once with a maintenance update.")
        if not self.standby.manager.is_running():
            raise BenchError("Start the bench first.")
        self.ensure_room()

    def start_record(self) -> None:
        """Save what a recovery needs. From here on the bench accepts no other task."""
        self.record.revisions = {
            app.config.name: (app.config.branch, app.installed_hash)
            for app in self.bench.apps()
            if not app.is_linked
        }
        self.record.is_earlier_unfinished = OnlineUpdateRecord.load(self.bench.path) is not None
        self.record.save()
        os.environ[self.marker] = self.record.release

    def prepare(self) -> None:
        """Bring the bench to the new release while the standby serves."""
        self.ensure_idle()
        self.start_step("standby", "Starting a standby on the running release")
        self.report("Copying the running release to a standby...")
        self.standby.create()
        self.standby.take_over()
        self.report("The standby serves the sites.")
        self.record.move_to(UpdatePhase.UPDATING)
        self.start_step("update", "Updating and building the apps")
        self.update_code()
        self.start_step("backup", "Backing up the sites")
        self.back_up_sites()
        self.start_step("expand", "Preparing the databases for the new release")
        self.migrate_sites("expand")
        self.checker.check_jobs(self.release_env)

    def ensure_idle(self) -> None:
        """Raise when a task or a migration may still change the bench. Checked after the record is saved,
        so one that starts meanwhile sees the record."""
        from pilot.internal.tasks.process import TASK_ID_ENV
        from pilot.managers.task import TaskReader

        if self.bench.migrations.current():
            raise BenchError("Finish the current update or migration first.")
        own_id = os.environ.get(TASK_ID_ENV)
        for task in TaskReader(self.bench.path).list_tasks(limit=None, include_unlisted=True):
            if task.status.is_active and task.task_id != own_id:
                raise BenchError(f"Wait for the task {task.command} ({task.task_id}) to end first.")

    def ensure_room(self) -> None:
        """Raise when the server cannot run the bench twice while it builds."""
        room = UpdateRoom(self.standby)
        room.ensure_disk_space()
        if not self.is_forced:
            room.ensure_memory()
            room.ensure_not_busy()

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
        self.bench.processes.get_app_definitions()  # raises for a declaration that cannot run
        self.standby.get_sandbox_properties()  # the same for the sandbox paths
        self.migrate_sites("plan")
        self.record.has_built = True
        self.record.save()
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
        return {**os.environ, "FRAPPE_RELEASE": self.record.release}

    def migrate_sites(self, step: str) -> None:
        """Run one step on every site."""
        for site in self.bench.sites():
            self.migrate_site(site, step)

    def migrate_site(self, site: "Site", step: str) -> None:
        """Run one step on a site. A step that met a lock changed nothing it cannot repeat."""
        started = time.monotonic()
        for _attempt in range(self.retries):
            result = self.run_step(site, step)
            if result["status"] == "done":
                self.report(f"{site.config.name}: {step} took {time.monotonic() - started:.1f} s")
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

    def restore(self, is_interrupted: bool = False) -> None:
        """Put the old revisions back and serve from the bench again."""
        self.report("Going back to the release the sites had...")
        if self.record.phase is not UpdatePhase.COPYING:
            self.record.move_to(UpdatePhase.UPDATING)
            if not self.standby.is_in_charge:
                self.standby.take_over()
                self.report("The standby serves the sites again.")
            self.restore_code(is_interrupted)
            self.record.move_to(UpdatePhase.COPYING)
        if self.standby.has_taken_over:
            self.standby.hand_back()
        self.standby.remove()
        self.record.close()
        self.report("The sites run on the release they had.")

    def restore_code(self, is_interrupted: bool) -> None:
        """Put the apps, the environment and the assets back. A killed command can leave any app half
        changed, so an interrupted update returns every app."""
        revisions = self.record.revisions
        apps = [app for app in self.bench.apps() if app.config.name in revisions]
        if is_interrupted:
            for app in apps:
                app.clear_interrupted_checkout()
        else:
            apps = [app for app in apps if app.installed_hash != revisions[app.config.name][1]]
        if not apps:
            return
        for app in apps:
            app.return_to(*revisions[app.config.name])
        names = {app.config.name for app in apps}
        self.bench._reinstall_apps(names, self.report)
        if self.record.has_built:
            self.bench._rebuild_assets(names, self.report, is_going_back=True)

    def stop_leftover_commands(self) -> None:
        """Stop the commands an interrupted update left running, such as a git checkout or a migrate step."""
        from pilot.internal.tasks.process_identity import ProcessInspector

        inspector, entry = ProcessInspector(), f"{self.marker}={self.record.release}"
        deadline = time.monotonic() + self.stop_seconds
        while pids := inspector.get_pids_with_entry(entry):
            is_late = time.monotonic() > deadline
            for pid in pids:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL if is_late else signal.SIGTERM)
            time.sleep(0.5)

    def complete(self) -> None:
        """Remove the standby and run the last steps, or tell the operators which part failed."""
        self.start_step("finish", "Finishing")
        try:
            self.record.move_to(UpdatePhase.FINISHING)
            self.standby.remove()
            self.run_last_steps()
        except Exception as error:
            self.notify_incomplete(error)
            raise
        self.record.close()
        self.report("The online update is complete.")

    def switch(self) -> None:
        """Serve from the bench, and raise when the new release does not work. An interrupted update may have
        done part of it."""
        self.record.move_to(UpdatePhase.SWITCHING)
        self.start_step("switch", "Switching to the new release and watching it")
        self.report("Switching to the new release...")
        self.standby.hand_back(before_switch=self.check_release)
        self.report(f"The new release serves the sites. Watching it for {self.watch_seconds} s...")
        self.checker.watch(self.record.switched_at or 0, self.watch_seconds)

    def check_release(self) -> None:
        """Try the new release before users get it."""
        self.report("Checking the new release...")
        self.checker.check(self.standby.port, self.bench.config.http_port)
        if self.record.switched_at is None:
            self.record.switched_at = self.checker.log_size
            self.record.save()

    def run_last_steps(self) -> None:
        """Run what waited for the old release to stop. The bench is whole by now, so a failure here does
        not hold it: the release that fixes the failure has to get in."""
        try:
            self.ensure_idle()  # an unfinished update let go of the bench
            self.restart_other_processes()
            self.finish()
        except BaseException:
            self.record.move_to(UpdatePhase.UNFINISHED)
            raise

    def restart_other_processes(self) -> None:
        """Restart realtime when its code changed, and the processes apps declare. A release can add or drop
        some of those."""
        manager = self.standby.manager
        definitions = manager.process_definitions
        realtime = manager._is_realtime_stale(definitions)
        stale = [pd for pd in definitions if pd.app is not None or (realtime and pd.name == "socketio")]
        self.bench.processes.apply()
        if stale:
            manager.restart_processes(stale)
        self.bench.processes.save_realtime_folders()

    def finish(self) -> None:
        """Run the last step on every site, then raise for those where it failed. Safe to run again."""
        failures = []
        for site in self.bench.sites():
            try:
                self.migrate_site(site, "finish")
            except BenchError as error:
                failures.append(site.config.name)
                self.report(f"{site.config.name}: finish failed.\n{error}")
        if failures:
            raise BenchError(f"The last step of the online update failed for {', '.join(failures)}.")

    def notify_recovered(self, outcome: str) -> None:
        """Tell the operators how an interrupted update ended, as Pilot recovers it by itself."""
        from pilot.core.notification.events import raise_event

        raise_event(
            self.bench,
            event="online_update_recovered",
            title="An interrupted online update was recovered",
            category="Updates",
            severity="Warning",
            message=outcome,
        )

    def notify_incomplete(self, error: Exception) -> None:
        """Tell the operators, as an update can run with nobody watching."""
        from pilot.core.notification.events import raise_event

        command = f"pilot -b {self.bench.config.name} online-update --recover"
        raise_event(
            self.bench,
            event="online_update_incomplete",
            title="The online update is not complete",
            category="Updates",
            severity="Error",
            message=f"{error}\nRun again: {command}",
        )
