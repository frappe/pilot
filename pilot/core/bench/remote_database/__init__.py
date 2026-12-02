from __future__ import annotations

import secrets
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from pilot.config import MariaDBConfig
from pilot.core.bench.remote_database.site_database import get_rows
from pilot.exceptions import BenchError

if TYPE_CHECKING:
    from pilot.core.bench import Bench
    from pilot.core.bench.remote_database.migration import RemoteDatabaseMigration
    from pilot.core.bench.remote_database.site_database import SiteDatabase
    from pilot.managers.database import MariaDBManager
    from pilot.managers.database.remote_mariadb import RemoteMariaDBManager


class RemoteDatabaseSetup:
    """Point a host and every bench on it at the MariaDB on a database VM. The host starts on Pilot's local
    MariaDB, is unassigned (it has no server yet), or has no benches yet.

    From a local server: without `migrate` the host must have no sites, and the local server and its data are
    deleted. With `migrate` the site databases are copied first, and the local server's data stays unless
    `delete_local_data` is set. The data also stays while the local server holds a database that the move did
    not copy. A host without a provisioned local server has nothing to remove. An unassigned host, or a host
    without benches, has nothing to copy, so it refuses `migrate`.
    """

    system_schemas = frozenset({"information_schema", "mysql", "performance_schema", "sys"})

    def __init__(
        self,
        benches_root: Path,
        benches: list[Bench],
        host: str,
        agent_token: str,
        port: int = 3306,
        agent_port: int = 7781,
        admin_user: str = "pilot",
        migrate: bool = False,
        delete_local_data: bool = False,
    ) -> None:
        self.benches_root = benches_root
        self.benches = benches
        self.host = host.strip()
        self.agent_token = agent_token.strip()
        self.port = port
        self.agent_port = agent_port
        self.admin_user = admin_user.strip()
        self.migrate = migrate
        self.delete_local_data = delete_local_data

    def run(self, on_progress: Callable[[str], None] = lambda message: None) -> None:
        """Take over the remote server, copy the site databases with `migrate`, point every bench at the remote
        server, then remove the local server when there is one."""
        from pilot.config.common import CommonConfig
        from pilot.managers.database.remote_mariadb import RemoteMariaDBManager

        local = CommonConfig.read(self.benches_root).mariadb
        remote = self.get_config()
        self.check(local, remote)
        migration = self.get_migration(local, remote, on_progress) if self.migrate else None
        if migration:
            migration.check()
        running = self.get_running_benches(self.benches)
        switch = RemoteDatabaseSwitch(self.benches_root, remote, self.benches, running, on_progress)

        on_progress(f"Taking over MariaDB on {self.host}")
        # A failed move leaves the admin account in place. The takeover of the next run resets it.
        manager = RemoteMariaDBManager(remote)
        manager.provision()
        self.report_confinement(manager, on_progress)
        if migration:
            # The migration stops the workloads for the copy and starts them again.
            migration.run(switch.run)
        else:
            switch.run()
            switch.start_workloads()
        if self.has_local_server(local):
            self.remove_local_server(local, migration.databases if migration else (), on_progress)

    def report_confinement(self, manager: RemoteMariaDBManager, on_progress: Callable[[str], None]) -> None:
        """Warn when the database VM reports that no enforcing AppArmor profile confines its server."""
        # An older agent does not report it, which means unknown.
        if manager.get_health().get("is_confined") is False:
            on_progress(
                f"Warning: MariaDB on {self.host} does not run under an enforcing AppArmor profile, so this "
                "host's database admin can make it write files as that VM's user outside Pilot's database "
                "directory. Use an image whose mariadbd profile is in enforce mode for the database VM."
            )

    def get_config(self) -> MariaDBConfig:
        """The remote server's settings, with a new admin password."""
        return MariaDBConfig(
            host=self.host,
            port=self.port,
            admin_user=self.admin_user,
            root_password=secrets.token_urlsafe(24),
            remote=True,
            agent_port=self.agent_port,
            agent_token=self.agent_token,
        )

    @staticmethod
    def get_running_benches(benches: list[Bench]) -> set[Path]:
        """The production benches whose workload runs. Only these run again after the move."""
        from pilot.managers.processes.local import ProcessManager

        return {
            bench.path
            for bench in benches
            if bench.config.production.enabled and ProcessManager.for_bench(bench).is_running()
        }

    def get_migration(
        self,
        local: MariaDBConfig,
        remote: MariaDBConfig,
        on_progress: Callable[[str], None],
    ) -> RemoteDatabaseMigration:
        """The copy of the site databases from the local server to the remote one."""
        from pilot.core.bench.remote_database.migration import RemoteDatabaseMigration
        from pilot.managers.database import MariaDBManager
        from pilot.managers.database.remote_mariadb import RemoteMariaDBManager

        return RemoteDatabaseMigration(
            MariaDBManager(local), RemoteMariaDBManager(remote), self.benches, on_progress
        )

    def check(self, local: MariaDBConfig, remote: MariaDBConfig) -> None:
        """Refuse before any change: a wrong engine, an incomplete server, or sites to lose without `migrate`. An
        unassigned host has no server, so its sites have no MariaDB databases to lose."""
        self.check_local_server(local)
        if self.delete_local_data and not self.migrate:
            raise BenchError("--delete-local-data applies only with --migrate.")
        remote.validate()
        if not (self.migrate or local.unassigned):
            self.check_no_sites(self.benches)

    def check_local_server(self, mariadb: MariaDBConfig) -> None:
        """Refuse a host that does not run its sites on a MariaDB server of its own that Pilot manages, unless it
        has no server or no benches yet. Refuse the database VM itself, and `migrate` where there is nothing to
        copy."""
        if mariadb.dedicated:
            raise BenchError("This VM is a database server. Run the command on the app VM.")
        if self.benches and not any(bench.config.db_type == "mariadb" for bench in self.benches):
            raise BenchError("A remote database server is supported only for MariaDB benches.")
        if mariadb.existing:
            raise BenchError("This host uses an existing MariaDB server that Pilot does not manage.")
        if mariadb.remote:
            raise BenchError(f"This host already uses the MariaDB server on {mariadb.host}.")
        if mariadb.unassigned and self.migrate:
            raise BenchError("This host has no local MariaDB server to copy from.")
        if not self.benches and self.migrate:
            raise BenchError(
                "This host has no benches, so it has no sites to copy. Run the command without --migrate."
            )

    @staticmethod
    def check_no_sites(benches: list[Bench]) -> None:
        """Refuse sites, whose databases a move without `migrate` would leave on the local server."""
        if sites := sorted(
            f"{bench.config.name}/{site.config.name}" for bench in benches for site in bench.sites()
        ):
            raise BenchError(
                f"These sites keep their databases on the local server: {', '.join(sites)}. "
                "Run the command with --migrate to copy them to the remote server."
            )

    @staticmethod
    def has_local_server(local: MariaDBConfig) -> bool:
        """Whether Pilot provisioned a MariaDB server of its own on this host, which the move removes."""
        from pilot.managers.database import MariaDBManager

        return not local.unassigned and MariaDBManager(local).is_provisioned()

    def remove_local_server(
        self, local: MariaDBConfig, copied: Sequence[SiteDatabase], on_progress: Callable[[str], None]
    ) -> None:
        """Stop the local server and remove its units. Its data stays when `get_reason_to_keep_data` gives one."""
        from pilot.managers.database import MariaDBManager

        manager = MariaDBManager(local)
        reason = self.get_reason_to_keep_data(manager, copied)
        on_progress("Removing the local MariaDB server")
        manager.remove_local_server(keep_data=reason is not None)
        if reason is not None:
            on_progress(
                f"The local server's data stays in {manager.state_dir}. Delete it with `rm -rf {manager.state_dir}` "
                f"{reason}."
            )

    def get_reason_to_keep_data(self, manager: MariaDBManager, copied: Sequence[SiteDatabase]) -> str | None:
        """When to delete the local server's data that stays, or None when the move deletes it.

        1. A migration keeps it unless `delete_local_data` is set.
        2. A database that the move did not copy keeps it, as a site created during the move has.
        3. A list of databases that cannot be read keeps it.
        """
        if self.migrate and not self.delete_local_data:
            return "once the sites work on the remote server"
        try:
            names = set(get_rows(manager, "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA;"))
        except (subprocess.SubprocessError, OSError) as error:
            return f"after you check its databases. Pilot could not list them: {error}"
        if uncopied := sorted(names - self.system_schemas - {database.name for database in copied}):
            return (
                f"after you move or back up the databases that the move did not copy: {', '.join(uncopied)}"
            )
        return None


class RemoteDatabaseSwitch:
    """Point every bench and every copied site of a host at the remote server. When a step fails, put back what
    it changed, so the host keeps its previous database settings and the move can run again. Of the production
    workloads, only those in `running` run afterwards."""

    def __init__(
        self,
        benches_root: Path,
        remote: MariaDBConfig,
        benches: list[Bench],
        running: set[Path],
        on_progress: Callable[[str], None],
    ) -> None:
        self.benches_root = benches_root
        self.remote = remote
        self.benches = benches
        self.running = running
        self.on_progress = on_progress
        self.previous_common: MariaDBConfig | None = None
        self.had_common_config = True
        self.previous: dict[Path, MariaDBConfig] = {}
        self.pointed: list[tuple[SiteDatabase, dict[str, object]]] = []
        self.rewritten: list[Bench] = []

    def run(self, databases: Sequence[SiteDatabase] = ()) -> None:
        """Switch the host to the remote server, or restore it and raise."""
        try:
            self.apply(databases)
        except BaseException as error:
            self.restore(error)
            raise

    def apply(self, databases: Sequence[SiteDatabase]) -> None:
        """Save the remote server, point each copied site at it, then rewrite each bench for it. No workload
        starts here: a site must not write to the remote server while a later bench can still fail and undo
        the switch."""
        self.on_progress("Saving the remote server for every bench on this host")
        self.save()
        for database in databases:
            self.pointed.append((database, database.point_site_at(self.remote)))
        for bench in self.benches:
            self.on_progress(f"Pointing {bench.config.name} at the remote server")
            self.rewritten.append(bench)
            self.rebuild(bench, start=False)

    def save(self) -> None:
        """Write the remote server to common_config.toml, which every bench on the host shares. A host without
        benches may not have the benches directory yet."""
        from pilot.config.common import CommonConfig

        self.benches_root.mkdir(parents=True, exist_ok=True)
        with CommonConfig.open(self.benches_root) as common:
            self.had_common_config = CommonConfig.path(self.benches_root).exists()
            self.previous_common = common.mariadb
            common.mariadb = replace(self.remote)
        for bench in self.benches:
            self.previous[bench.path] = bench.config.mariadb
            bench.config.mariadb = replace(self.remote)

    def rebuild(self, bench: Bench, start: bool) -> None:
        """Rewrite the bench's common_site_config.json and process set for the server its config names."""
        bench.write_common_site_config()
        # The web unit of a production bench must stop depending on the local server before it goes.
        bench.rebuild_process_set(self.on_progress, start=start)

    def start_workloads(self) -> None:
        """Start each workload that ran before the move and that the rebuild left stopped."""
        from pilot.managers.processes.local import ProcessManager

        for bench in self.benches:
            if bench.path not in self.running:
                continue
            manager = ProcessManager.for_bench(bench)
            if not manager.is_running():
                self.on_progress(f"Starting bench {bench.config.name}")
                manager.start_workload()

    def restore(self, error: BaseException) -> None:
        """Put back this host's previous database settings where `apply` changed them. A step that fails is
        noted on `error`."""
        self.on_progress("Restoring this host's previous database settings")
        self.attempt(self.restore_config, "common_config.toml may still name the remote server", error)
        for database, previous in self.pointed:
            restore_site = partial(database.restore_connection, previous)
            self.attempt(restore_site, f"{database.label} still connects to the remote server", error)
        for bench in self.rewritten:
            state = f"bench {bench.config.name} may still be set up for the remote server"
            self.attempt(partial(self.rebuild, bench, bench.path in self.running), state, error)

    def restore_config(self) -> None:
        """Put back the previous server in each bench's config and in common_config.toml. A common_config.toml
        that `save` created is deleted again."""
        from pilot.config.common import CommonConfig

        for bench in self.benches:
            if bench.path in self.previous:
                bench.config.mariadb = self.previous[bench.path]
        if self.previous_common is None:
            return
        if not self.had_common_config:
            CommonConfig.path(self.benches_root).unlink(missing_ok=True)
            return
        with CommonConfig.open(self.benches_root) as common:
            common.mariadb = self.previous_common

    @staticmethod
    def attempt(step: Callable[[], None], state: str, error: BaseException) -> None:
        """Run a restore step. A failure is noted on `error` with the state it leaves."""
        try:
            step()
        except Exception as failure:
            error.add_note(
                f"Pilot could not restore this host's previous database settings, so {state}: {failure}"
            )
