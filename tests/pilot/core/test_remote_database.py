from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from pilot.config import MariaDBConfig
from pilot.core.database import QueryResult, make_database
from pilot.core.database.engines.mariadb import SLOW_LOG_COLLECT_BYTES, SLOW_LOG_OVERLAP_BYTES
from pilot.core.database.engines.remote_mariadb import RemoteMariaDB
from pilot.exceptions import DatabaseError
from tests.pilot.core.test_slow_log import LOG

VARIABLES = {
    "SELECT @@datadir": "/var/lib/mysql/",
    "SELECT @@log_output": "FILE",
    "SELECT @@slow_query_log_file": "/var/log/mysql/mariadb-slow.log",
    "SELECT @@log_error": "/var/log/mysql/error.log",
    "SELECT @@log_bin_index": "mysql-bin.index",
}


def _database(agent: MagicMock) -> RemoteMariaDB:
    database = RemoteMariaDB("fdaa::3", 3306, "pilot", "secret", "", agent=agent)
    database.get_scalar = VARIABLES.get  # type: ignore[method-assign]
    return database


def test_a_remote_config_gets_an_engine_that_reads_the_server_through_the_agent() -> None:
    mariadb = MariaDBConfig(host="fdaa::3", port=3306, remote=True, agent_token="token")
    config = SimpleNamespace(db_type="mariadb", mariadb=mariadb)

    database = make_database(config)  # type: ignore[arg-type]

    assert isinstance(database, RemoteMariaDB)
    assert (database.agent.agent.base_url, database.agent.agent.token) == ("http://[fdaa::3]:7781", "token")


def test_slow_queries_are_read_from_the_tail_of_the_remote_log() -> None:
    agent = MagicMock()
    agent.get_file.return_value = {"exists": True, "size_bytes": len(LOG), "text": LOG}
    database = _database(agent)

    with patch.object(RemoteMariaDB, "get_global_variables", return_value={"slow_query_log": "ON"}):
        report = database.get_slow_queries()

    assert report.log_path == "/var/log/mysql/mariadb-slow.log"
    assert [query.database for query in report.queries] == ["site_one", "site_two"]
    path, tail_bytes = agent.get_file.call_args.args[0], agent.get_file.call_args.kwargs["tail_bytes"]
    assert path == "/var/log/mysql/mariadb-slow.log" and tail_bytes > 0


def test_a_missing_remote_log_reports_no_file() -> None:
    agent = MagicMock()
    agent.get_file.return_value = {"exists": False, "size_bytes": 0, "text": ""}

    assert _database(agent).get_error_log_file() is None


@pytest.mark.parametrize(
    ("answer", "size_bytes"),
    [
        pytest.param({"exists": True, "size_bytes": 4096, "text": ""}, 4096, id="sized"),
        pytest.param(DatabaseError("refused"), 0, id="refused"),
    ],
)
def test_relative_files_are_sized_inside_the_remote_data_directory(answer: object, size_bytes: int) -> None:
    agent = MagicMock()
    agent.get_file.side_effect = [answer]

    assert _database(agent)._variable_file_size("@@log_bin_index") == size_bytes
    agent.get_file.assert_called_once_with("/var/lib/mysql/mysql-bin.index")


@pytest.mark.parametrize(
    ("answer", "free_bytes"),
    [
        pytest.param(10 * 1024**3, 10 * 1024**3, id="reachable"),
        pytest.param(DatabaseError("unreachable"), None, id="unreachable"),
    ],
)
def test_free_disk_comes_from_the_agent(answer: object, free_bytes: int | None) -> None:
    agent = MagicMock()
    agent.get_free_disk_bytes.side_effect = [answer]

    assert _database(agent).get_free_disk_bytes() == free_bytes


@pytest.mark.parametrize(
    ("host", "size_bytes"),
    [
        pytest.param("localhost", 7, id="local-server"),
        # An external server's files are on its own host, even when this host has a file of the same name.
        pytest.param("10.0.0.5", 0, id="other-host"),
    ],
)
def test_local_files_still_resolve_against_the_data_directory(
    tmp_path: Path, host: str, size_bytes: int
) -> None:
    from pilot.core.database.engines.mariadb import MariaDB

    (tmp_path / "mysql-bin.index").write_text("x" * 7)
    database = MariaDB(host, 3306, "root", "", "")
    database.get_scalar = {"SELECT @@log_bin_index": "mysql-bin.index", "SELECT @@datadir": str(tmp_path)}.get  # type: ignore[method-assign]

    assert database._variable_file_size("@@log_bin_index") == size_bytes


def _agent_with_file(size_bytes: int, **state: object) -> MagicMock:
    """An agent that sends the file's state for a stat and LOG for a tail."""
    agent = MagicMock()
    agent.get_file.side_effect = lambda path, tail_bytes=0: (
        {"exists": True, "size_bytes": size_bytes, "text": LOG if tail_bytes else "", **state}
    )
    return agent


@pytest.mark.parametrize(
    ("previous_size", "size", "tail_bytes"),
    [
        pytest.param(5000, 5000, None, id="unchanged-reads-nothing"),
        pytest.param(5000, 9000, 4000 + SLOW_LOG_OVERLAP_BYTES, id="grown-reads-the-growth-with-overlap"),
        pytest.param(0, 50 * 1024**2, SLOW_LOG_COLLECT_BYTES, id="first-read-is-capped"),
        pytest.param(9000, 5000, SLOW_LOG_COLLECT_BYTES, id="truncated-is-read-fresh"),
    ],
)
def test_the_monitor_reads_only_what_the_slow_log_grew_by(
    previous_size: int, size: int, tail_bytes: int | None
) -> None:
    agent = _agent_with_file(size)

    rows, log_size_bytes = _database(agent).get_new_slow_queries(None, previous_size)

    # One stat answers both whether the file exists and its size.
    stats = [call for call in agent.get_file.call_args_list if not call.kwargs.get("tail_bytes")]
    tails = [
        call.kwargs["tail_bytes"] for call in agent.get_file.call_args_list if call.kwargs.get("tail_bytes")
    ]
    assert (len(stats), tails, log_size_bytes) == (1, [tail_bytes] if tail_bytes else [], size)
    assert len(rows) == (3 if tail_bytes else 0)


@pytest.mark.parametrize(
    ("state", "modified_ms"),
    [
        pytest.param({"modified_ms": 1794489601000}, 1794489601000, id="sent-by-the-agent"),
        pytest.param({}, None, id="older-agent-sends-none"),
    ],
)
def test_binlog_times_come_from_the_database_vm(tmp_path: Path, state: dict, modified_ms: int | None) -> None:
    """A host moved with --migrate keeps its old data directory, with binlogs of the same names."""
    (tmp_path / "mysql-bin.000001").write_bytes(b"x")
    agent = _agent_with_file(4096, **state)
    database = _database(agent)
    database.get_scalar = {
        "SELECT @@log_bin": 1,
        "SELECT @@log_bin_basename": str(tmp_path / "mysql-bin"),
    }.get  # type: ignore[method-assign]
    logs = QueryResult(columns=["Log_name", "File_size"], rows=[["mysql-bin.000001", 4096]], duration_ms=0)

    with patch.object(RemoteMariaDB, "execute", return_value=logs):
        files = database.get_binlog_files()

    assert [(file.name, file.modified_ms) for file in files] == [("mysql-bin.000001", modified_ms)]
    agent.get_file.assert_called_once_with(str(tmp_path / "mysql-bin.000001"))
