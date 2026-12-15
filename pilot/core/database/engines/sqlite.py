from __future__ import annotations

import time
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import quote

from pilot.core.database.base import Database, QueryResult
from pilot.core.database.engines.helpers import MAX_ROWS
from pilot.exceptions import DatabaseError

BUSY_TIMEOUT_SECONDS = 15.0


class SQLite(Database):
    placeholder = "?"

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path

    def _connect(self, read_only: bool = False, timeout: float = BUSY_TIMEOUT_SECONDS):
        """A new connection."""
        import sqlite3

        if read_only and self._db_path != ":memory:":
            uri = f"file:{quote(str(Path(self._db_path).resolve()))}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=timeout)
        else:
            conn = sqlite3.connect(self._db_path, timeout=timeout)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        return conn

    def execute(self, query: str, read_only: bool = True, *, params: Sequence = ()) -> QueryResult:
        """Run the query and return its result."""
        import sqlite3

        start = time.monotonic()
        try:
            conn = self._connect(read_only=read_only)
        except sqlite3.Error as exc:
            raise DatabaseError(str(exc)) from exc
        try:
            if read_only:
                conn.execute("PRAGMA query_only = 1")
            cursor = conn.execute(query, tuple(params))
            if cursor.description:
                columns = [d[0] for d in cursor.description]
                raw = cursor.fetchmany(MAX_ROWS + 1)
                truncated = len(raw) > MAX_ROWS
                rows = [list(r) for r in raw[:MAX_ROWS]]
            else:
                columns, rows, truncated = [], [], False
            affected = cursor.rowcount or 0
            if not read_only:
                conn.commit()
            return QueryResult(
                columns=columns,
                rows=rows,
                duration_ms=(time.monotonic() - start) * 1000,
                truncated=truncated,
                affected_rows=affected,
            )
        except sqlite3.Error as exc:
            conn.rollback()
            raise DatabaseError(str(exc)) from exc
        finally:
            conn.close()

    def get_tables(self) -> list[str]:
        """The table names."""
        conn = self._connect()
        try:
            cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
            return [r[0] for r in cursor.fetchall()]
        finally:
            conn.close()

    def get_table_columns(self, table: str) -> list[dict]:
        """The columns of a table."""
        conn = self._connect()
        try:
            cursor = conn.execute(f"PRAGMA table_info({self.quote_identifier(table)})")
            return [{"name": r["name"], "type": r["type"]} for r in cursor.fetchall()]
        finally:
            conn.close()

    def get_schema(self) -> list[dict]:
        """Every table with its columns."""
        conn = self._connect()
        try:
            cursor = conn.execute(
                "SELECT m.name AS tbl, p.name AS col, p.type AS typ "
                "FROM sqlite_master m JOIN pragma_table_info(m.name) p "
                "WHERE m.type = 'table' ORDER BY m.name, p.cid"
            )
            columns_by_table: dict[str, list[dict]] = {}
            for r in cursor.fetchall():
                columns_by_table.setdefault(r["tbl"], []).append({"name": r["col"], "type": r["typ"]})
            return [{"name": t, "columns": cols} for t, cols in columns_by_table.items()]
        finally:
            conn.close()

    def collect_metrics(self) -> dict:
        """Database file, WAL and page metrics for monitoring."""
        import sqlite3
        from contextlib import closing

        path = Path(self._db_path)
        if not path.is_file():
            return {}
        files = [path, Path(f"{path}-wal"), Path(f"{path}-shm")]
        try:
            with closing(self._connect(read_only=True, timeout=1.0)) as conn:
                pragmas = {
                    key: int(conn.execute(f"PRAGMA {key}").fetchone()[0])
                    for key in ("page_count", "page_size", "freelist_count")
                }
                journal_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0] or "")
        except sqlite3.Error as exc:
            raise DatabaseError(str(exc)) from exc
        return {
            "db_bytes": files[0].stat().st_size,
            "wal_bytes": files[1].stat().st_size if files[1].is_file() else 0,
            "shm_bytes": files[2].stat().st_size if files[2].is_file() else 0,
            **pragmas,
            "journal_mode": journal_mode,
        }

    # SQLite has no server: no process list, connections, lock waits, or
    # binary log. Falls back to Database's default implementations.
