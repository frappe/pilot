from __future__ import annotations

import importlib.util
import os
import re
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import SupportsFloat

from pilot.core.database.base import (
    BinlogFile,
    BinlogStatus,
    Database,
    DatabaseProcess,
    DatabaseSize,
    LockWaitRow,
    LockWaitStatus,
    PerformanceSection,
    QueryResult,
    StorageComponent,
    TableSize,
)
from pilot.core.database.deadlocks import DeadlockLog, DeadlockReport
from pilot.core.database.engines.helpers import (
    DEFAULT_CONNECT_TIMEOUT,
    MAX_ROWS,
    file_modified_ms,
    is_local_host,
    rows_as_dicts,
    validated_process_id,
)
from pilot.core.database.engines.mariadb_performance import MariaDBPerformanceReport
from pilot.core.database.slow_log import SlowLogFile, SlowQueryReport
from pilot.core.database.slow_queries import (
    CURSOR_TEXT_LENGTH,
    QUERY_TEXT_LENGTH,
    SlowLogPosition,
    slow_row_key,
)
from pilot.exceptions import DatabaseConnectError, DatabaseError

# The most of the slow log file one collect reads; a larger backlog is read over the next collects.
SLOW_LOG_COLLECT_BYTES = 2 * 1024 * 1024
# The largest long_query_time and min_examined_row_limit MariaDB and MySQL accept. Both are needed:
# log_queries_not_using_indexes logs a scan of an unindexed table whatever its time.
UNLOGGED_QUERY_SECONDS = 31536000
UNLOGGED_EXAMINED_ROWS = 4294967295
PERFORMANCE_SCHEMA_ADVICE = (
    "Performance Schema is off, so only queries slower than long_query_time are seen. "
    "Set performance_schema = ON and restart MariaDB to see the total time of every query pattern, "
    "including fast queries that run very often. "
    "The default statement instruments and digest consumer are enough; it uses about 200 to 500 MB of memory."
)


class MariaDB(Database):
    def __init__(
        self,
        host: str,
        port: int,
        user: str,
        password: str,
        database: str,
        socket: str | None = None,
        connect_timeout: int = DEFAULT_CONNECT_TIMEOUT,
    ) -> None:
        self._host = host
        self._port = port
        self._user = user
        self._password = password
        self._database = database
        self._socket = socket
        self._connect_timeout = connect_timeout

    @property
    def has_driver(self) -> bool:
        """Whether this Python can import PyMySQL."""
        return importlib.util.find_spec("pymysql") is not None

    @property
    def connection_settings(self) -> dict:
        """How to connect, for a query run by another interpreter."""
        return {
            "engine": "mariadb",
            "host": self._host,
            "port": self._port,
            "user": self._user,
            "password": self._password,
            "database": self._database,
            "socket": self._socket,
            "connect_timeout": self._connect_timeout,
        }

    def _connect(self):
        """A new connection."""
        import pymysql
        import pymysql.cursors

        try:
            return pymysql.connect(
                host=self._host,
                port=self._port,
                user=self._user,
                password=self._password,
                database=self._database or None,
                unix_socket=self._socket,
                connect_timeout=self._connect_timeout,
                cursorclass=pymysql.cursors.DictCursor,
                # PyMySQL 1.2 negotiates TLS by default; on loopback it only adds ~13 ms per connect.
                ssl_disabled=is_local_host(self._host, self._socket),
            )
        except pymysql.err.OperationalError as exc:
            raise DatabaseConnectError(f"Could not connect to MariaDB: {exc}") from exc

    def _connect_unlogged(self):
        """A new connection whose statements the slow log skips."""
        connection = self._connect()
        with connection.cursor() as cursor:
            cursor.execute(
                "SET SESSION long_query_time = %s, min_examined_row_limit = %s",
                (UNLOGGED_QUERY_SECONDS, UNLOGGED_EXAMINED_ROWS),
            )
        return connection

    def quote_identifier(self, name: str) -> str:
        """The name quoted as an identifier."""
        return "`{}`".format(name.replace("`", ""))

    def execute(self, query: str, read_only: bool = True, *, params: Sequence = ()) -> QueryResult:
        """Run the query, read-only by default, and return its result."""
        import pymysql
        import pymysql.cursors

        conn = self._connect()
        start = time.monotonic()
        try:
            # Tuples, not dicts: a dict row keeps one value per column name, so `a.name, b.name` would repeat a.name.
            with conn.cursor(pymysql.cursors.Cursor) as cursor:
                if read_only:
                    cursor.execute("START TRANSACTION READ ONLY")
                cursor.execute(query, tuple(params) or None)
                if cursor.description:
                    columns = [d[0] for d in cursor.description]
                    raw = list(cursor.fetchmany(MAX_ROWS + 1))
                    truncated = len(raw) > MAX_ROWS
                    rows = [list(row) for row in raw[:MAX_ROWS]]
                else:
                    columns, rows, truncated = [], [], False
                affected = cursor.rowcount or 0
            if read_only:
                conn.rollback()
            else:
                conn.commit()
            return QueryResult(
                columns=columns,
                rows=rows,
                duration_ms=(time.monotonic() - start) * 1000,
                truncated=truncated,
                affected_rows=affected,
            )
        except pymysql.Error as exc:
            conn.rollback()
            raise DatabaseError(str(exc)) from exc
        finally:
            conn.close()

    def get_tables(self) -> list[str]:
        """The table names."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SHOW TABLES")
                return [next(iter(r.values())) for r in cursor.fetchall()]
        finally:
            conn.close()

    def get_table_columns(self, table: str) -> list[dict]:
        """The columns of a table."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(f"SHOW COLUMNS FROM {self.quote_identifier(table)}")
                return [{"name": r["Field"], "type": r["Type"]} for r in cursor.fetchall()]
        finally:
            conn.close()

    def get_schema(self) -> list[dict]:
        """Every table with its columns."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SHOW TABLES")
                tables = [next(iter(r.values())) for r in cursor.fetchall()]
                cursor.execute(
                    "SELECT TABLE_NAME AS tbl, COLUMN_NAME AS col, COLUMN_TYPE AS typ "
                    "FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() "
                    "ORDER BY TABLE_NAME, ORDINAL_POSITION"
                )
                columns_by_table: dict[str, list[dict]] = {}
                for r in cursor.fetchall():
                    columns_by_table.setdefault(r["tbl"], []).append({"name": r["col"], "type": r["typ"]})
            return [{"name": t, "columns": columns_by_table.get(t, [])} for t in tables]
        finally:
            conn.close()

    def get_global_status(self) -> dict[str, str]:
        """The global status values."""
        return self._name_value_pairs("SHOW GLOBAL STATUS")

    def get_global_variables(self) -> dict[str, str]:
        """The global variables."""
        return self._name_value_pairs("SHOW GLOBAL VARIABLES")

    def is_slow_log_enabled(self) -> bool:
        """Whether the slow query log is on."""
        return self.get_global_variables().get("slow_query_log") == "ON"

    def get_slow_queries(self, database: str = "", limit: int = 100) -> SlowQueryReport:
        """Slow log file entries grouped by normalized query, and the slow queries running now."""
        variables = self.get_global_variables()
        long_query_time = float(variables.get("long_query_time") or 0)
        performance_schema_enabled = variables.get("performance_schema") == "ON"
        path = self.get_slow_log_path()
        return SlowQueryReport(
            log_path=str(path) if path else None,
            enabled=variables.get("slow_query_log") == "ON",
            long_query_time=long_query_time,
            queries=SlowLogFile(path).get_top_queries(database, limit) if path else [],
            running=[
                process
                for process in self.get_process_list(database)
                if process.command == "Query" and (process.duration_seconds or 0) > long_query_time
            ],
            performance_schema_enabled=performance_schema_enabled,
            performance_schema_advice="" if performance_schema_enabled else PERFORMANCE_SCHEMA_ADVICE,
        )

    def get_new_slow_queries(
        self, since: tuple[str, str, int] | None, position: SlowLogPosition | None = None
    ) -> tuple[list[dict], SlowLogPosition | None]:
        """New slow log rows and the file position to read from next.

        The log file is read from `position` when the server writes one, else mysql.slow_log after `since`.
        Without a position only the file tail is read, and rows up to `since` are dropped.
        """
        path = self.get_slow_log_path()
        if path is None:
            return self.scan_slow_queries(since=since), None
        entries, next_position = SlowLogFile(path).get_new_entries(position, SLOW_LOG_COLLECT_BYTES)
        rows = [entry.to_row() for entry in entries]
        if position is None:
            rows = [row for row in rows if since is None or slow_row_key(row) > since]
        return rows, next_position

    def get_slow_log_path(self) -> Path | None:
        """The slow log file, or None when it is not written to a file here."""
        if "FILE" not in str(self.get_scalar("SELECT @@log_output")):
            return None
        return self.get_local_log_path("@@slow_query_log_file")

    def scan_slow_queries(self, since: tuple[str, str, int] | None = None, limit: int = 5000) -> list[dict]:
        """New mysql.slow_log rows across all schemas, oldest first, for aggregation.

        `mysql.slow_log` has no auto-increment id, so `start_time` alone can't
        page past a batch boundary that lands mid-group of same-timestamp rows:
        a strict `>` drops the rest of the group, and `>=` with no secondary
        key can return the same arbitrary rows forever if a group exceeds
        `limit`. `(start_time, sql_text)` alone still ties for the same query
        text logged at the same instant against a different db (or, on the
        same connection, back-to-back); `thread_id` (the connection) breaks
        that too, so `(start_time, sql_text, thread_id)` is as unique a
        composite key as this table can give us. Row-constructor comparison
        keyset-pages past ties in a stable order, so every row is eventually
        reached exactly once. The key uses a prefix of sql_text, so a huge
        logged query is not sent back in the next scan."""
        select = (
            f"SELECT db, LEFT(sql_text, {QUERY_TEXT_LENGTH}) AS sql_text, query_time, start_time, thread_id "
            "FROM mysql.slow_log "
        )
        order = f"ORDER BY start_time ASC, LEFT(sql_text, {CURSOR_TEXT_LENGTH}) ASC, thread_id ASC LIMIT %s"
        conn = self._connect_unlogged()
        try:
            with conn.cursor() as cursor:
                if since:
                    cursor.execute(
                        f"{select}WHERE (start_time, LEFT(sql_text, {CURSOR_TEXT_LENGTH}), thread_id) > (%s, %s, %s) "
                        f"{order}",
                        (since[0], since[1], since[2], int(limit)),
                    )
                else:
                    cursor.execute(f"{select}{order}", (int(limit),))
                return list(cursor.fetchall())
        finally:
            conn.close()

    def _name_value_pairs(self, query: str) -> dict[str, str]:
        """The name and value pairs a SHOW query returns."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                cursor.execute(query)
                return {r["Variable_name"]: r["Value"] for r in cursor.fetchall()}
        finally:
            conn.close()

    def get_process_list(self, database: str = "") -> list[DatabaseProcess]:
        """The open connections, for one database or all."""
        rows = rows_as_dicts(self.execute("SHOW FULL PROCESSLIST"))
        return [
            DatabaseProcess(
                id=int(row["Id"]),
                user=row["User"],
                host=row["Host"],
                database=row["db"],
                command=row["Command"],
                state=row["State"] or None,
                duration_seconds=float(row["Time"]) if row["Time"] is not None else None,
                query=row["Info"],
            )
            for row in rows
            if not database or row["db"] == database
        ]

    def get_database_size(self) -> DatabaseSize:
        """The size of the database, or of every database."""
        breakdown = self._grouped_sizes("table_name" if self._database else "table_schema")
        return DatabaseSize(
            data_bytes=sum(part.data_bytes for part in breakdown),
            index_bytes=sum(part.index_bytes for part in breakdown),
            claimable_bytes=sum(part.claimable_bytes or 0 for part in breakdown),
            free_bytes=self.get_free_disk_bytes(),
            breakdown=breakdown,
        )

    def get_table_sizes(self) -> list[TableSize]:
        """The size of each table."""
        return self._grouped_sizes("table_name")

    def _grouped_sizes(self, column: str) -> list[TableSize]:
        """The sizes grouped by table or schema."""
        result = self.execute(
            f"SELECT {column}, COALESCE(SUM(data_length), 0), COALESCE(SUM(index_length), 0), "
            "COALESCE(SUM(data_free), 0) FROM information_schema.TABLES "
            f"WHERE {self._size_scope} GROUP BY {column} "
            "ORDER BY SUM(data_length + index_length) DESC"
        )
        return [
            TableSize(
                name=row[0],
                data_bytes=int(row[1]),
                index_bytes=int(row[2]),
                claimable_bytes=int(row[3]),
            )
            for row in result.rows
        ]

    @property
    def _size_scope(self) -> str:
        """DATABASE() keeps the scope in the connection instead of interpolating
        a name; a connection with no database covers every user schema."""
        if self._database:
            return "table_schema = DATABASE()"
        return "table_schema NOT IN ('information_schema', 'performance_schema', 'mysql', 'sys')"

    def kill_process(self, process_id: int) -> None:
        """Drop a connection and roll back whatever it was running."""
        self.execute(f"KILL CONNECTION {validated_process_id(process_id)}", read_only=False)

    def get_active_connections(self) -> int:
        """The number of open connections."""
        return self.get_status_value("Threads_connected")

    def get_lock_waits(self) -> LockWaitStatus:
        """The InnoDB row lock waits."""
        return LockWaitStatus(
            current_waits=self.get_status_value("Innodb_row_lock_current_waits"),
            total_waits=self.get_status_value("Innodb_row_lock_waits"),
            timeout_seconds=int(self.get_scalar("SELECT @@innodb_lock_wait_timeout")),
        )

    def get_lock_wait_rows(self, database: str = "") -> list[LockWaitRow]:
        """Each row is one lock wait: the waiting transaction with its state, query and row
        counts, and the transaction blocking it. INNODB_TRX has no database column, so the
        owning connection supplies it."""
        result = self.execute(
            "SELECT w.requesting_trx_id, l.lock_type, l.lock_mode, l.lock_table, l.lock_index, "
            "t.trx_state, UNIX_TIMESTAMP(t.trx_started), t.trx_query, t.trx_rows_locked, t.trx_rows_modified, p.DB, "
            "w.blocking_trx_id, b.trx_mysql_thread_id AS blocking_thread_id, b.trx_query AS blocking_query "
            "FROM information_schema.INNODB_LOCK_WAITS w "
            "JOIN information_schema.INNODB_LOCKS l ON l.lock_id = w.requested_lock_id "
            "JOIN information_schema.INNODB_TRX t ON t.trx_id = w.requesting_trx_id "
            "LEFT JOIN information_schema.INNODB_TRX b ON b.trx_id = w.blocking_trx_id "
            "LEFT JOIN information_schema.PROCESSLIST p ON p.ID = t.trx_mysql_thread_id"
        )
        rows = [row for row in result.rows if not database or row[10] == database]
        return [
            LockWaitRow(
                id=str(row[0]),
                type=row[1],
                mode=row[2],
                table=row[3],
                index=row[4],
                state=row[5],
                started=_utc_iso(row[6]),
                query=row[7],
                rows_locked=int(row[8]) if row[8] is not None else None,
                rows_modified=int(row[9]) if row[9] is not None else None,
                blocking_id=str(row[11]) if row[11] is not None else None,
                blocking_thread_id=int(row[12]) if row[12] is not None else None,
                blocking_query=row[13],
            )
            for row in rows
        ]

    def get_deadlocks(
        self,
        database: str = "",
        limit: int = 50,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> DeadlockReport:
        """Deadlocks InnoDB printed to the error log, which must be a file on this host."""
        print_all = str(self.get_scalar("SELECT @@innodb_print_all_deadlocks")) in ("1", "ON")
        path = self.get_error_log_path()
        if path is None:
            return DeadlockReport(log_path=None, print_all_deadlocks=print_all)
        return DeadlockReport(
            str(path), print_all, DeadlockLog(path).get_deadlocks(database, limit, since, until)
        )

    def get_error_log_path(self) -> Path | None:
        """None when errors go to stderr (the journal) or the file is out of reach."""
        return self.get_local_log_path("@@log_error")

    def get_local_log_path(self, variable: str) -> Path | None:
        """The readable file a log variable names, on this host only."""
        if not is_local_host(self._host, self._socket):
            return None
        value = str(self.get_scalar(f"SELECT {variable}") or "")
        if not value:
            return None
        path = Path(value)
        if not path.is_absolute():
            path = Path(self.get_data_directory() or ".") / path
        return path if path.is_file() and os.access(path, os.R_OK) else None

    def get_time_consuming_queries(
        self, database: str = "", limit: int = 20, offset: int = 0
    ) -> PerformanceSection:
        """The queries that use the most time."""
        return MariaDBPerformanceReport(self._connect_unlogged, database).get_time_consuming_queries(limit, offset)

    def get_full_table_scan_queries(
        self, database: str = "", limit: int = 20, offset: int = 0
    ) -> PerformanceSection:
        """The queries that scan full tables."""
        return MariaDBPerformanceReport(self._connect_unlogged, database).get_full_table_scan_queries(limit, offset)

    def get_unused_indexes(self, database: str = "", limit: int = 20, offset: int = 0) -> PerformanceSection:
        """The indexes no query uses."""
        return MariaDBPerformanceReport(self._connect_unlogged, database).get_unused_indexes(limit, offset)

    def get_redundant_indexes(
        self, database: str = "", limit: int = 20, offset: int = 0
    ) -> PerformanceSection:
        """The indexes another index covers."""
        return MariaDBPerformanceReport(self._connect_unlogged, database).get_redundant_indexes(limit, offset)

    @property
    def is_performance_schema_enabled(self) -> bool:
        """Whether the Performance Schema is on."""
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                return MariaDBPerformanceReport(self._connect).is_performance_schema_enabled(cursor)
        finally:
            connection.close()

    def get_binlog_status(self) -> BinlogStatus:
        """Whether binary logging is on, with the file count and size."""
        files = self.get_binlog_files()
        if not files:
            return BinlogStatus(enabled=False, file_count=0, size_bytes=0)
        return BinlogStatus(
            enabled=True,
            file_count=len(files),
            size_bytes=sum(file.size_bytes for file in files),
        )

    def get_binlog_files(self) -> list[BinlogFile]:
        """An enabled binlog always has at least one file (the active one),
        so an empty list doubles as "binlog is off"."""
        if not int(self.get_scalar("SELECT @@log_bin")):
            return []
        directory = Path(str(self.get_scalar("SELECT @@log_bin_basename"))).parent
        logs = self.execute("SHOW BINARY LOGS")
        name_column = logs.columns.index("Log_name")
        size_column = logs.columns.index("File_size")
        return [
            BinlogFile(
                name=row[name_column],
                size_bytes=int(row[size_column]),
                modified_ms=file_modified_ms(directory / row[name_column]),
            )
            for row in logs.rows
        ]

    def purge_binlogs(self, up_to: str) -> None:
        """Delete binlogs older than up_to; the named file itself is kept.

        PURGE is server-managed: it refuses the active file and updates the
        binlog index, so it is safe where deleting files on disk is not."""
        names = [file.name for file in self.get_binlog_files()]
        if up_to not in names:
            raise DatabaseError(f"Unknown binlog file: {up_to}")
        self.execute(f"PURGE BINARY LOGS TO '{up_to}'", read_only=False)

    def get_data_directory(self) -> str | None:
        """The data directory, or None for a remote server."""
        if not is_local_host(self._host, self._socket):
            return None
        return str(self.get_scalar("SELECT @@datadir"))

    def get_schema_sizes(self) -> dict[str, int]:
        """The disk space each schema's InnoDB tablespace files take. InnoDB keeps
        these sizes itself, so this needs no read access to the 0700 data directory
        and does not open every table as information_schema.TABLES does."""
        result = self.execute(
            "SELECT SUBSTRING_INDEX(name, '/', 1), SUM(allocated_size) "
            "FROM information_schema.INNODB_SYS_TABLESPACES WHERE name LIKE '%/%' GROUP BY 1"
        )
        return {decode_schema_directory(row[0]): int(row[1] or 0) for row in result.rows}

    def get_storage_components(self) -> list[StorageComponent]:
        """The disk use of the binary logs, logs and other server files."""
        data_dir = Path(self.get_data_directory() or ".")
        return [
            StorageComponent("binlog", "binary log", self.get_binlog_status().size_bytes),
            StorageComponent("error_log", "error log", self._variable_file_size("@@log_error", data_dir)),
            StorageComponent(
                "slow_log",
                "slow query log",
                self._variable_file_size("@@slow_query_log_file", data_dir),
            ),
            StorageComponent(
                "binlog_index",
                "binary log index",
                self._variable_file_size("@@log_bin_index", data_dir),
            ),
        ]

    def _variable_file_size(self, variable: str, data_dir: Path) -> int:
        """Size of the file a system variable points at. Unset variables and
        unreadable paths both mean "nothing to count here"."""
        value = str(self.get_scalar(f"SELECT {variable}") or "")
        if not value:
            return 0
        path = Path(value)
        if not path.is_absolute():
            path = data_dir / path
        try:
            return path.stat().st_size
        except OSError:
            return 0

    def get_status_value(self, variable: str) -> int:
        """One global status value; raise for an unknown one."""
        result = self.execute("SHOW GLOBAL STATUS LIKE %s", params=[variable])
        if not result.rows:
            raise DatabaseError(f"Unknown status variable: {variable}")
        return int(result.rows[0][1])


def decode_schema_directory(name: str) -> str:
    """MariaDB writes characters outside [A-Za-z0-9_] in a schema's file names
    as @ and four hex digits, so `my-site` lives in `my@002dsite`."""
    return re.sub(r"@([0-9a-f]{4})", lambda match: chr(int(match[1], 16)), name)


def _utc_iso(epoch: SupportsFloat | None) -> str | None:
    """INNODB_TRX times are server-local with no zone; an epoch turned UTC reads the same everywhere."""
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch), tz=UTC).isoformat()
