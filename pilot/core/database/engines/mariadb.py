from __future__ import annotations

import importlib.util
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
    is_local_host,
    rows_as_dicts,
    validated_process_id,
)
from pilot.core.database.engines.mariadb_performance import MariaDBPerformanceReport
from pilot.core.database.log_file import LogFile
from pilot.core.database.slow_log import SlowLogFile, SlowQueryReport
from pilot.core.database.slow_queries import slow_row_key
from pilot.exceptions import DatabaseConnectError, DatabaseError

# The monitor collects every minute, so a short tail holds everything new.
SLOW_LOG_COLLECT_BYTES = 2 * 1024 * 1024
# Read again before the previous end of the slow log, so an entry that was half written then is read whole. The
# parser drops an entry cut at the start of a tail.
SLOW_LOG_OVERLAP_BYTES = 64 * 1024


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
        """Slow log entries grouped by normalized query, read from the slow log file."""
        variables = self.get_global_variables()
        enabled = variables.get("slow_query_log") == "ON"
        long_query_time = float(variables.get("long_query_time") or 0)
        log = self.get_slow_log_file()
        if log is None:
            return SlowQueryReport(log_path=None, enabled=enabled, long_query_time=long_query_time)
        queries = SlowLogFile(log).get_top_queries(database, limit)
        return SlowQueryReport(str(log.path), enabled, long_query_time, queries)

    def get_new_slow_queries(
        self, since: tuple[str, str, int] | None, log_size_bytes: int = 0
    ) -> tuple[list[dict], int]:
        """Slow log rows after `since`, and the log file's size now (0 for mysql.slow_log). Rows come from the
        log file when the server writes one, else mysql.slow_log. `log_size_bytes` is the file's size at the
        previous read: a file of that size is not read, a larger one only from a little before that size."""
        log = self.get_slow_log_file()
        if log is None:
            return self.scan_slow_queries(since=since), 0
        size_bytes = log.size_bytes
        if size_bytes == log_size_bytes:
            return [], size_bytes
        # A smaller file was rotated or truncated, so its whole tail is new.
        tail_bytes = SLOW_LOG_COLLECT_BYTES
        if size_bytes > log_size_bytes:
            tail_bytes = min(size_bytes - log_size_bytes + SLOW_LOG_OVERLAP_BYTES, SLOW_LOG_COLLECT_BYTES)
        rows = [entry.to_row() for entry in SlowLogFile(log).get_entries(tail_bytes)]
        return [row for row in rows if since is None or slow_row_key(row) > since], size_bytes

    def get_slow_log_file(self) -> LogFile | None:
        """The slow log file, or None when it is not written to a file Pilot can read."""
        if "FILE" not in str(self.get_scalar("SELECT @@log_output")):
            return None
        return self.get_log_file("@@slow_query_log_file")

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
        reached exactly once."""
        conn = self._connect()
        try:
            with conn.cursor() as cursor:
                if since:
                    cursor.execute(
                        "SELECT db, sql_text, query_time, start_time, thread_id FROM mysql.slow_log "
                        "WHERE (start_time, sql_text, thread_id) > (%s, %s, %s) "
                        "ORDER BY start_time ASC, sql_text ASC, thread_id ASC LIMIT %s",
                        (since[0], since[1], since[2], int(limit)),
                    )
                else:
                    cursor.execute(
                        "SELECT db, sql_text, query_time, start_time, thread_id FROM mysql.slow_log "
                        "ORDER BY start_time ASC, sql_text ASC, thread_id ASC LIMIT %s",
                        (int(limit),),
                    )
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
        log = self.get_error_log_file()
        if log is None:
            return DeadlockReport(log_path=None, print_all_deadlocks=print_all)
        return DeadlockReport(
            str(log.path), print_all, DeadlockLog(log).get_deadlocks(database, limit, since, until)
        )

    def get_error_log_file(self) -> LogFile | None:
        """None when errors go to stderr (the journal) or the file is out of reach."""
        return self.get_log_file("@@log_error")

    @property
    def has_server_files(self) -> bool:
        """Whether Pilot can read the server's files: only when it runs on this host."""
        return is_local_host(self._host, self._socket)

    def get_log_file(self, variable: str) -> LogFile | None:
        """The readable file a log variable names, or None when it is unset, missing or out of reach."""
        if not self.has_server_files or (path := self.get_variable_path(variable)) is None:
            return None
        file = self.open_server_file(path)
        return file if file.is_readable else None

    def get_variable_path(self, variable: str) -> Path | None:
        """The path a file variable names, resolved against the data directory, or None when unset."""
        value = str(self.get_scalar(f"SELECT {variable}") or "")
        if not value:
            return None
        path = Path(value)
        return path if path.is_absolute() else Path(str(self.get_scalar("SELECT @@datadir"))) / path

    def open_server_file(self, path: Path) -> LogFile:
        """A file of the server, on the host it runs on."""
        return LogFile(path)

    def get_time_consuming_queries(
        self, database: str = "", limit: int = 20, offset: int = 0
    ) -> PerformanceSection:
        """The queries that use the most time."""
        return MariaDBPerformanceReport(self._connect, database).get_time_consuming_queries(limit, offset)

    def get_full_table_scan_queries(
        self, database: str = "", limit: int = 20, offset: int = 0
    ) -> PerformanceSection:
        """The queries that scan full tables."""
        return MariaDBPerformanceReport(self._connect, database).get_full_table_scan_queries(limit, offset)

    def get_unused_indexes(self, database: str = "", limit: int = 20, offset: int = 0) -> PerformanceSection:
        """The indexes no query uses."""
        return MariaDBPerformanceReport(self._connect, database).get_unused_indexes(limit, offset)

    def get_redundant_indexes(
        self, database: str = "", limit: int = 20, offset: int = 0
    ) -> PerformanceSection:
        """The indexes another index covers."""
        return MariaDBPerformanceReport(self._connect, database).get_redundant_indexes(limit, offset)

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
        sizes = self.get_binlog_sizes()
        return BinlogStatus(enabled=bool(sizes), file_count=len(sizes), size_bytes=sum(sizes.values()))

    def get_binlog_sizes(self) -> dict[str, int]:
        """The size of each binlog file, oldest first. An enabled binlog always has at least one file (the
        active one), so an empty dict doubles as "binlog is off"."""
        if not int(self.get_scalar("SELECT @@log_bin")):
            return {}
        logs = self.execute("SHOW BINARY LOGS")
        name_column = logs.columns.index("Log_name")
        size_column = logs.columns.index("File_size")
        return {row[name_column]: int(row[size_column]) for row in logs.rows}

    def get_binlog_files(self) -> list[BinlogFile]:
        """The binlog files with their sizes and, where the server's files can be read, their times."""
        sizes = self.get_binlog_sizes()
        if not sizes or not self.has_server_files:
            return [BinlogFile(name, size_bytes, None) for name, size_bytes in sizes.items()]
        directory = Path(str(self.get_scalar("SELECT @@log_bin_basename"))).parent
        return [
            BinlogFile(name, size_bytes, self.open_server_file(directory / name).modified_ms)
            for name, size_bytes in sizes.items()
        ]

    def purge_binlogs(self, up_to: str) -> None:
        """Delete binlogs older than up_to; the named file itself is kept.

        PURGE is server-managed: it refuses the active file and updates the
        binlog index, so it is safe where deleting files on disk is not."""
        if up_to not in self.get_binlog_sizes():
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
        return [
            StorageComponent("binlog", "binary log", self.get_binlog_status().size_bytes),
            StorageComponent("error_log", "error log", self._variable_file_size("@@log_error")),
            StorageComponent(
                "slow_log",
                "slow query log",
                self._variable_file_size("@@slow_query_log_file"),
            ),
            StorageComponent(
                "binlog_index",
                "binary log index",
                self._variable_file_size("@@log_bin_index"),
            ),
        ]

    def _variable_file_size(self, variable: str) -> int:
        """Size of the file a system variable points at. Unset variables and
        unreadable paths both mean "nothing to count here"."""
        if not self.has_server_files or (path := self.get_variable_path(variable)) is None:
            return 0
        return self.open_server_file(path).size_bytes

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
