from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, PropertyMock, patch

import pytest

from pilot.core.database.base import (
    BinlogFile,
    BinlogStatus,
    DatabaseProcess,
    DatabaseSize,
    FullTableScanQuery,
    LockWaitRow,
    LockWaitStatus,
    PerformanceSection,
    RedundantIndex,
    StorageComponent,
    TableSize,
    TimeConsumingQuery,
    UnusedIndex,
)
from pilot.core.database.deadlocks import Deadlock, DeadlockReport, DeadlockTransaction
from pilot.core.database.engines import MariaDB
from pilot.core.database.host import DatabaseHost, actions
from pilot.core.database.slow_log import SlowQuery, SlowQueryReport
from pilot.core.peer.action import Action
from pilot.core.peer.wire import InvalidRequestError
from pilot.exceptions import DatabaseError

Kind = actions.PerformanceSectionKind


def defined_actions() -> set[str]:
    return {value.name for value in vars(actions).values() if isinstance(value, Action)}


@pytest.fixture
def make_database() -> Iterator[Mock]:
    """The factory of the admin engine that the handlers run on."""
    with patch("pilot.core.database.host.handlers.make_database") as factory:
        yield factory


@pytest.fixture
def engine(make_database: Mock) -> Mock:
    return make_database.return_value


def make_host() -> DatabaseHost:
    return DatabaseHost.for_config(Mock(), Path("/benches"))


def test_every_database_action_has_a_handler(tmp_path: Path) -> None:
    assert DatabaseHost.for_config(Mock(), tmp_path).peer.capabilities == defined_actions()


def test_every_database_action_is_in_the_database_group() -> None:
    assert all(name.startswith("database.") for name in defined_actions())


PROCESS = DatabaseProcess(
    id=7,
    user="app",
    host="localhost:53422",
    database="_8703c0ab425e4c70",
    command="Query",
    state=None,
    duration_seconds=3.5,
    query=None,
)
LOCK_WAIT = LockWaitRow(
    id="42",
    type="RECORD",
    mode="X",
    table="tabDoc",
    index=None,
    state="LOCK WAIT",
    started="2026-01-01T00:00:00+00:00",
    query="UPDATE tabDoc SET x=1",
    rows_locked=3,
    rows_modified=None,
    blocking_id="41",
    blocking_thread_id=9,
    blocking_query=None,
)
DEADLOCKS = DeadlockReport(
    log_path="/var/lib/mysql/mariadb-error.log",
    print_all_deadlocks=True,
    deadlocks=[
        Deadlock(
            time="2026-11-12T07:00:00+00:00",
            transactions=[
                DeadlockTransaction(
                    number=1,
                    transaction_id="100",
                    thread_id=5,
                    query="UPDATE tabA SET x=1",
                    database="_8703c0ab425e4c70",
                    table="tabA",
                    index="PRIMARY",
                    lock_mode="X",
                ),
                DeadlockTransaction(number=2, victim=True),
            ],
        )
    ],
)
SLOW_QUERIES = SlowQueryReport(
    log_path="/var/lib/mysql/mariadb-slow.log",
    enabled=True,
    long_query_time=1.0,
    queries=[
        SlowQuery(
            database="_8703c0ab425e4c70",
            query="SELECT * FROM tabA WHERE x = ?",
            calls=3,
            duration_seconds=4.5,
            rows_examined=30,
            rows_sent=3,
            example="SELECT * FROM tabA WHERE x = 1",
        )
    ],
)
SIZE = DatabaseSize(
    data_bytes=10,
    index_bytes=20,
    claimable_bytes=None,
    free_bytes=None,
    total_bytes=30,
    breakdown=[TableSize(name="_8703c0ab425e4c70", data_bytes=10, index_bytes=20, claimable_bytes=None)],
)
ROUND_TRIPS = [
    pytest.param("get_process_list", [PROCESS], lambda host: host.get_processes(), id="processes"),
    pytest.param("get_lock_wait_rows", [LOCK_WAIT], lambda host: host.get_lock_wait_rows(), id="lock waits"),
    pytest.param("get_deadlocks", DEADLOCKS, lambda host: host.get_deadlocks(), id="deadlocks"),
    pytest.param(
        "get_deadlocks",
        DeadlockReport(log_path=None, print_all_deadlocks=False),
        lambda host: host.get_deadlocks(),
        id="no error log",
    ),
    pytest.param("get_slow_queries", SLOW_QUERIES, lambda host: host.get_slow_queries(), id="slow queries"),
    pytest.param(
        "get_slow_queries",
        SlowQueryReport(log_path=None, enabled=False, long_query_time=0.0),
        lambda host: host.get_slow_queries(),
        id="no slow log",
    ),
    pytest.param("get_database_size", SIZE, lambda host: host.get_size(), id="size"),
    pytest.param("get_free_disk_bytes", 855949434880, lambda host: host.get_free_disk_bytes(), id="free"),
    pytest.param("get_free_disk_bytes", None, lambda host: host.get_free_disk_bytes(), id="no free"),
    pytest.param(
        "get_binlog_files",
        [BinlogFile("mysql-bin.000001", 1024, 17), BinlogFile("mysql-bin.000002", 0, None)],
        lambda host: host.get_binlog_files(),
        id="binlog files",
    ),
    pytest.param(
        "get_storage_components",
        [StorageComponent("binlog", "binary log", 50), StorageComponent("slow_log", "slow query log", 0)],
        lambda host: host.get_storage_components(),
        id="storage components",
    ),
    pytest.param(
        "get_schema_sizes",
        {"_8703c0ab425e4c70": 500, "mysql": 100},
        lambda host: host.get_schema_sizes(),
        id="schema sizes",
    ),
    pytest.param(
        "get_data_directory", "/var/lib/mysql/", lambda host: host.get_data_directory(), id="data directory"
    ),
    pytest.param("get_data_directory", None, lambda host: host.get_data_directory(), id="remote server"),
]


@pytest.mark.parametrize(("method", "value", "call"), ROUND_TRIPS)
def test_a_response_survives_the_json_round_trip(
    engine: Mock, method: str, value: object, call: Callable[[DatabaseHost], object]
) -> None:
    getattr(engine, method).return_value = value

    assert call(make_host()) == value


def test_diagnostics_survive_the_json_round_trip(engine: Mock) -> None:
    engine.get_active_connections.return_value = 3
    engine.get_lock_waits.return_value = LockWaitStatus(current_waits=1, total_waits=9, timeout_seconds=50)
    engine.get_binlog_status.return_value = BinlogStatus(enabled=True, file_count=2, size_bytes=4096)
    type(engine).is_performance_schema_enabled = PropertyMock(return_value=True)

    assert make_host().get_diagnostics() == actions.DatabaseDiagnostics(
        active_connections=3,
        lock_waits=LockWaitStatus(current_waits=1, total_waits=9, timeout_seconds=50),
        binlog=BinlogStatus(enabled=True, file_count=2, size_bytes=4096),
        performance_schema_enabled=True,
    )


def test_metrics_survive_the_json_round_trip(make_database: Mock) -> None:
    engine = make_database.return_value = Mock(spec=MariaDB)
    engine.get_global_status.return_value = {"Threads_connected": "3", "Questions": "120"}
    engine.get_global_variables.return_value = {"innodb_buffer_pool_size": "134217728", "port": "3306"}

    assert make_host().get_metrics() == actions.DatabaseMetrics(
        status={"Threads_connected": "3", "Questions": "120"},
        innodb_buffer_pool_size="134217728",
        max_connections=None,
    )


def test_only_mariadb_reports_metrics(engine: Mock) -> None:
    with pytest.raises(NotImplementedError):
        make_host().get_metrics()


def test_slow_log_status_survives_the_json_round_trip(make_database: Mock) -> None:
    make_database.return_value = Mock(spec=MariaDB, **{"is_slow_log_enabled.return_value": True})

    assert make_host().is_slow_log_enabled is True


def test_only_mariadb_writes_a_slow_log(engine: Mock) -> None:
    assert make_host().is_slow_log_enabled is False
    engine.is_slow_log_enabled.assert_not_called()


SECTION_ROWS = [
    pytest.param(
        Kind.TIME_CONSUMING_QUERIES,
        "get_time_consuming_queries",
        TimeConsumingQuery(
            database="_8703c0ab425e4c70",
            query="SELECT ?",
            percent=62.5,
            calls=4,
            average_time_ms=1.5,
            total_time_ms=6.0,
        ),
        id="time consuming queries",
    ),
    pytest.param(
        Kind.FULL_TABLE_SCAN_QUERIES,
        "get_full_table_scan_queries",
        FullTableScanQuery(database=None, query=None, calls=2, rows_sent=1, rows_examined=900),
        id="full table scans",
    ),
    pytest.param(
        Kind.UNUSED_INDEXES,
        "get_unused_indexes",
        UnusedIndex(database="_8703c0ab425e4c70", table="tabUser", index="email"),
        id="unused indexes",
    ),
    pytest.param(
        Kind.REDUNDANT_INDEXES,
        "get_redundant_indexes",
        RedundantIndex(
            database="_8703c0ab425e4c70",
            table="tabUser",
            redundant_index="lft",
            redundant_index_columns="lft",
            dominant_index="lft_rgt",
            dominant_index_columns="lft,rgt",
        ),
        id="redundant indexes",
    ),
]


@pytest.mark.parametrize(("kind", "method", "row"), SECTION_ROWS)
def test_a_performance_section_keeps_its_row_type(engine: Mock, kind: Kind, method: str, row: object) -> None:
    section = PerformanceSection(data=[row], has_next_page=True)
    getattr(engine, method).return_value = section

    assert make_host().get_performance_section(kind, "_8703c0ab425e4c70", 20, 40) == section
    getattr(engine, method).assert_called_once_with("_8703c0ab425e4c70", 20, 40)


def test_an_empty_performance_section_covers_the_whole_server(engine: Mock) -> None:
    engine.get_unused_indexes.return_value = PerformanceSection(data=[], has_next_page=False)

    section = make_host().get_performance_section(Kind.UNUSED_INDEXES, None, 20, 0)

    assert section == PerformanceSection(data=[], has_next_page=False)
    engine.get_unused_indexes.assert_called_once_with("", 20, 0)


def test_deadlock_filters_reach_the_engine_unchanged(engine: Mock) -> None:
    since = datetime(2026, 11, 12, 7, 0, 0, 500, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    until = datetime(2026, 11, 12, 8, 0, tzinfo=UTC)
    engine.get_deadlocks.return_value = DeadlockReport(log_path=None, print_all_deadlocks=False)

    make_host().get_deadlocks("my-site", since, until)

    engine.get_deadlocks.assert_called_once_with("my-site", since=since, until=until)


def test_kill_and_purge_reach_the_engine(engine: Mock) -> None:
    host = make_host()

    host.kill_process(4096)
    host.purge_binlogs("mysql-bin.000002")

    engine.kill_process.assert_called_once_with(4096)
    engine.purge_binlogs.assert_called_once_with("mysql-bin.000002")


OUT_OF_BOUNDS = [
    pytest.param(actions.GET_PROCESSES, actions.DatabaseScope(""), id="empty database name"),
    pytest.param(actions.GET_LOCK_WAIT_ROWS, actions.DatabaseScope("x" * 65), id="long database name"),
    pytest.param(actions.GET_SLOW_QUERIES, actions.DatabaseScope("site\ndb"), id="control character"),
    pytest.param(actions.KILL_PROCESS, actions.ProcessId(2**64), id="process id past 64 bits"),
    pytest.param(
        actions.GET_DEADLOCKS,
        actions.DeadlockFilter(None, "2026-11-12T07:00:00", None),
        id="moment without an offset",
    ),
    pytest.param(actions.GET_DEADLOCKS, actions.DeadlockFilter(None, None, "yesterday"), id="free text"),
    pytest.param(
        actions.GET_PERFORMANCE_SECTION,
        actions.PerformanceSectionPage(Kind.UNUSED_INDEXES, None, 20, -(2**63) - 1),
        id="offset past 64 bits",
    ),
    pytest.param(actions.PURGE_BINLOGS, actions.BinlogPurge("../mysql-bin.000001"), id="binlog path"),
]


@pytest.mark.parametrize(("action", "request_value"), OUT_OF_BOUNDS)
def test_a_request_out_of_bounds_never_reaches_the_engine(
    make_database: Mock, action: Action, request_value: object
) -> None:
    with pytest.raises(InvalidRequestError):
        make_host().peer.call(action, request_value)

    make_database.assert_not_called()


def test_a_binlog_name_no_file_can_have_is_unknown(make_database: Mock) -> None:
    with pytest.raises(DatabaseError, match=r"^Unknown binlog file: \.\./mysql-bin\.000001$"):
        make_host().purge_binlogs("../mysql-bin.000001")

    make_database.assert_not_called()
