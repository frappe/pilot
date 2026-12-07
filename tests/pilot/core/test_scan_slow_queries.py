"""MariaDB.scan_slow_queries: (start_time, sql_text prefix, thread_id) is a
deterministic composite cursor, so pagination past a group of rows tied on
timestamp (and even sql_text, across dbs/connections) is stable across scans
instead of depending on undefined tie ordering."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from pilot.core.database.base import DatabaseProcess
from pilot.core.database.engines import MariaDB
from pilot.core.database.slow_log import SlowQueryReport
from pilot.core.database.slow_queries import slow_row_key


def _mariadb() -> MariaDB:
    return MariaDB(host="localhost", port=3306, user="root", password="", database="")


def _mock_connection(rows: list[dict]):
    cursor = MagicMock()
    cursor.fetchall.return_value = rows
    cursor.__enter__.return_value = cursor
    cursor.__exit__.return_value = False
    conn = MagicMock()
    conn.cursor.return_value = cursor
    return conn, cursor


def test_first_scan_has_no_since_clause() -> None:
    conn, cursor = _mock_connection([])
    with patch.object(MariaDB, "_connect", return_value=conn):
        _mariadb().scan_slow_queries()

    query = cursor.execute.call_args[0][0]
    assert "WHERE" not in query
    assert "ORDER BY start_time ASC, LEFT(sql_text, 255) ASC, thread_id ASC" in query


def test_scan_session_is_not_logged_as_slow() -> None:
    """log_queries_not_using_indexes logs a scan of the unindexed slow_log table
    whatever long_query_time is, so the row limit must be raised too."""
    conn, cursor = _mock_connection([])
    with patch.object(MariaDB, "_connect", return_value=conn):
        _mariadb().scan_slow_queries()

    first_query, first_params = cursor.execute.call_args_list[0][0]
    assert first_query == "SET SESSION long_query_time = %s, min_examined_row_limit = %s"
    assert first_params == (31536000, 4294967295)


def test_performance_report_reads_are_not_logged_as_slow() -> None:
    conn, cursor = _mock_connection([])
    with patch.object(MariaDB, "_connect", return_value=conn):
        _mariadb().get_time_consuming_queries()

    first_query = cursor.execute.call_args_list[0][0][0]
    assert first_query.startswith("SET SESSION long_query_time")


def test_scan_reads_only_a_prefix_of_sql_text() -> None:
    conn, cursor = _mock_connection([])
    with patch.object(MariaDB, "_connect", return_value=conn):
        _mariadb().scan_slow_queries(since=("2026-01-01T00:00:00", "SELECT 1", 4))

    query = cursor.execute.call_args[0][0]
    assert "SELECT db, LEFT(sql_text, 4096) AS sql_text," in query


def test_rescan_uses_composite_keyset_cursor() -> None:
    conn, cursor = _mock_connection([
        {"db": "a", "sql_text": "SELECT 2", "query_time": 1.0, "start_time": "2026-01-01T00:00:00", "thread_id": 5},
        {"db": "a", "sql_text": "SELECT 3", "query_time": 1.0, "start_time": "2026-01-01T00:00:01", "thread_id": 6},
    ])
    with patch.object(MariaDB, "_connect", return_value=conn):
        rows = _mariadb().scan_slow_queries(since=("2026-01-01T00:00:00", "SELECT 1", 4))

    query, params = cursor.execute.call_args[0]
    assert "(start_time, LEFT(sql_text, 255), thread_id) > (%s, %s, %s)" in query
    assert "ORDER BY start_time ASC, LEFT(sql_text, 255) ASC, thread_id ASC" in query
    assert params == ("2026-01-01T00:00:00", "SELECT 1", 4, 5000)
    assert [r["sql_text"] for r in rows] == ["SELECT 2", "SELECT 3"]


def _write_entry(path: Path, thread_id: int, query: str) -> None:
    with path.open("a") as log:
        log.write(
            f"# User@Host: one[one] @ localhost []\n# Thread_id: {thread_id}  Schema: site_one  QC_hit: No\n"
            "# Query_time: 2.0  Lock_time: 0.0  Rows_sent: 1  Rows_examined: 40\n"
            f"SET timestamp=1794489601;\n{query};\n"
        )


def test_log_file_is_read_from_the_saved_position_without_the_watermark(tmp_path: Path) -> None:
    """Entries in one second are not in text order, so after the first read only the offset decides what is new."""
    path = tmp_path / "slow.log"
    _write_entry(path, 1, "SELECT z")

    with patch.object(MariaDB, "get_slow_log_path", return_value=path):
        rows, position = _mariadb().get_new_slow_queries(since=None)
        assert [row["sql_text"] for row in rows] == ["SELECT z;"]

        _write_entry(path, 2, "SELECT a")
        rows, next_position = _mariadb().get_new_slow_queries(since=slow_row_key(rows[0]), position=position)

    assert [row["sql_text"] for row in rows] == ["SELECT a;"]
    assert next_position.offset == path.stat().st_size


def test_log_file_without_a_position_drops_rows_up_to_the_watermark(tmp_path: Path) -> None:
    path = tmp_path / "slow.log"
    _write_entry(path, 1, "SELECT a")
    _write_entry(path, 2, "SELECT b")

    with patch.object(MariaDB, "get_slow_log_path", return_value=path):
        first, _ = _mariadb().get_new_slow_queries(since=None)
        rows, _ = _mariadb().get_new_slow_queries(since=slow_row_key(first[0]))

    assert [row["sql_text"] for row in rows] == ["SELECT b;"]


def test_table_log_has_no_file_position() -> None:
    conn, _ = _mock_connection([{"sql_text": "SELECT 1"}])
    with (
        patch.object(MariaDB, "get_slow_log_path", return_value=None),
        patch.object(MariaDB, "_connect", return_value=conn),
    ):
        rows, position = _mariadb().get_new_slow_queries(since=None)

    assert position is None
    assert rows == [{"sql_text": "SELECT 1"}]


def _process(process_id: int, command: str, seconds: float) -> DatabaseProcess:
    return DatabaseProcess(process_id, "one", "localhost", "site_one", command, None, seconds, "SELECT 1")


def _slow_report(performance_schema: str, processes: list[DatabaseProcess]) -> SlowQueryReport:
    variables = {"slow_query_log": "ON", "long_query_time": "2.000000", "performance_schema": performance_schema}
    with (
        patch.object(MariaDB, "get_global_variables", return_value=variables),
        patch.object(MariaDB, "get_slow_log_path", return_value=None),
        patch.object(MariaDB, "get_process_list", return_value=processes) as process_list,
    ):
        report = _mariadb().get_slow_queries("site_one")
    process_list.assert_called_once_with("site_one")
    return report


def test_slow_report_lists_queries_running_longer_than_long_query_time() -> None:
    report = _slow_report("ON", [_process(1, "Query", 5), _process(2, "Query", 2), _process(3, "Sleep", 90)])

    assert [process.id for process in report.running] == [1]


def test_slow_report_advises_turning_on_performance_schema_only_when_it_is_off() -> None:
    off = _slow_report("OFF", [])
    on = _slow_report("ON", [])

    assert (off.performance_schema_enabled, on.performance_schema_enabled) == (False, True)
    assert "performance_schema = ON" in off.performance_schema_advice
    assert on.performance_schema_advice == ""
    assert off.log_path is None
    assert off.queries == []
