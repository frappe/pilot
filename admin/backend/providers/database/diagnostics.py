from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path

from pilot.config import BenchConfig
from pilot.core.database import Database, make_site_database, site_database_name
from pilot.core.database.host import DatabaseHost
from pilot.core.database.host.actions import PerformanceSectionKind
from pilot.core.peer.wire import InvalidRequestError
from pilot.exceptions import DatabaseError

NO_DATABASE_SERVER = "SQLite is a per-site database file, not a shared server"
NOT_SUPPORTED = "The selected engine does not support this operation"


class DatabaseDiagnosticsProvider:
    """Server-level diagnostics for the bench's database, shaped for JSON.

    A SQLite bench has no database server: every site owns a file under
    sites/<site>/db/. Only get_diagnostics() answers for such a bench;
    the rest raise DatabaseError.

    Timestamps stay raw (epoch ms) and sizes stay raw bytes; formatting
    belongs to the consumer.
    """

    def __init__(self, bench_root: Path, host: DatabaseHost | None = None, engine: str = "mariadb") -> None:
        self._bench_root = bench_root
        if host is not None:
            self._host: DatabaseHost | None = host
            self._engine = engine
            return
        config = BenchConfig.read(bench_root, validate=False)
        self._engine = config.db_type
        self._host = (
            None if config.db_type == "sqlite" else DatabaseHost.for_config(config, bench_root.parent)
        )

    def get_diagnostics(self) -> dict:
        """The database engine, version and status."""
        if self._host is None:
            return {"engine": self._engine, "supported": False, "reason": NO_DATABASE_SERVER}
        diagnostics = self._call(self._host.get_diagnostics)
        return {"engine": self._engine, "supported": True, **asdict(diagnostics)}

    def get_process_list(self, site: str = "") -> list[dict]:
        """The connections, for one site or all."""
        processes = self._call(self._require_server().get_processes, self._database_for(site))
        return [asdict(process) for process in processes]

    def kill_process(self, process_id: int) -> None:
        """Kill a connection."""
        self._call(self._require_server().kill_process, process_id)

    def get_lock_wait_rows(self, site: str = "") -> list[dict]:
        """The lock waits, for one site or all."""
        rows = self._call(self._require_server().get_lock_wait_rows, self._database_for(site))
        return [asdict(row) for row in rows]

    def get_deadlocks(
        self, site: str = "", since: datetime | None = None, until: datetime | None = None
    ) -> dict:
        """The deadlocks that match the filters."""
        server = self._require_server()
        return asdict(self._call(server.get_deadlocks, self._database_for(site), since, until))

    def get_slow_queries(self, site: str = "") -> dict:
        """The slow query report."""
        return asdict(self._call(self._require_server().get_slow_queries, self._database_for(site)))

    def get_time_consuming_queries(self, site: str = "", limit: int = 20, offset: int = 0) -> dict:
        """A page of the queries that use the most time."""
        return self.get_performance_section(
            PerformanceSectionKind.TIME_CONSUMING_QUERIES, site, limit, offset
        )

    def get_full_table_scan_queries(self, site: str = "", limit: int = 20, offset: int = 0) -> dict:
        """A page of the queries that scan full tables."""
        return self.get_performance_section(
            PerformanceSectionKind.FULL_TABLE_SCAN_QUERIES, site, limit, offset
        )

    def get_unused_indexes(self, site: str = "", limit: int = 20, offset: int = 0) -> dict:
        """A page of the unused indexes."""
        return self.get_performance_section(PerformanceSectionKind.UNUSED_INDEXES, site, limit, offset)

    def get_redundant_indexes(self, site: str = "", limit: int = 20, offset: int = 0) -> dict:
        """A page of the redundant indexes."""
        return self.get_performance_section(PerformanceSectionKind.REDUNDANT_INDEXES, site, limit, offset)

    def get_performance_section(
        self, kind: PerformanceSectionKind, site: str, limit: int, offset: int
    ) -> dict:
        """A page of one performance report section, for one site or the server."""
        server = self._require_server()
        return asdict(
            self._call(server.get_performance_section, kind, self._database_for(site), limit, offset)
        )

    def get_database_size(self, site: str = "") -> dict:
        """The database size, for one site or the server."""
        if not site:
            return asdict(self._call(self._require_server().get_size))
        size = self._call(self._site_connection(site).get_database_size)
        # A site's own user may not be allowed to read the server's data directory.
        if size.free_bytes is None and self._host is not None:
            size = replace(size, free_bytes=self._call(self._host.get_free_disk_bytes))
        return asdict(size)

    def get_table_sizes(self, site: str) -> list[dict]:
        """The table sizes of a site; raise without a site."""
        if not site:
            raise DatabaseError("A site is required to break sizes down by table.")
        return [asdict(table) for table in self._call(self._site_connection(site).get_table_sizes)]

    def get_binlog_files(self) -> list[dict]:
        """The binary log files."""
        return [asdict(file) for file in self._call(self._require_server().get_binlog_files)]

    def purge_binlogs(self, up_to: str) -> None:
        """Purge the binary logs before a file."""
        self._call(self._require_server().purge_binlogs, up_to)

    def _require_server(self) -> DatabaseHost:
        """The database host; raise when there is none."""
        if self._host is None:
            raise DatabaseError(NO_DATABASE_SERVER)
        return self._host

    def _site_connection(self, site: str) -> Database:
        """Sizes are read through a connection bound to the site's own database,
        so the engine scopes them without a database name reaching the query -
        and so PostgreSQL, whose table catalog is per-database, can see them."""
        try:
            return make_site_database(self._bench_root, site)
        except (FileNotFoundError, ValueError, KeyError) as exc:
            raise DatabaseError(f"Site '{site}' not found on this bench.") from exc

    def _database_for(self, site: str) -> str | None:
        """Resolve a site to the database it owns; None covers the whole server. Callers
        pass a site name, never a database name - the mapping is a server-side lookup so
        a client can't point diagnostics at an arbitrary database."""
        if not site:
            return None
        try:
            return site_database_name(self._bench_root, site) or None
        except (FileNotFoundError, ValueError) as exc:
            raise DatabaseError(f"Site '{site}' not found on this bench.") from exc

    @staticmethod
    def _call(fn, *args):
        """Engines that don't implement an operation raise NotImplementedError
        (see Database's defaults); surface that as a generic, engine-agnostic
        message the UI can key off of, without leaking engine internals. A request
        the database host refuses is a database error too."""
        try:
            return fn(*args)
        except NotImplementedError as exc:
            raise DatabaseError(NOT_SUPPORTED) from exc
        except InvalidRequestError as exc:
            raise DatabaseError(str(exc)) from exc
