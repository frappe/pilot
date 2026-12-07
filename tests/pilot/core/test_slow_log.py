from __future__ import annotations

from pathlib import Path

from pilot.core.database.slow_log import SlowLogFile

LOG = """/usr/sbin/mariadbd, Version: 11.8.3-MariaDB (MariaDB Server). started with:
Tcp port: 3310  Unix socket: /run/mysqld.sock
Time		    Id Command	Argument
# Time: 261112 13:20:01
# User@Host: one[one] @ localhost []
# Thread_id: 55  Schema: site_one  QC_hit: No
# Query_time: 2.000213  Lock_time: 0.000010  Rows_sent: 1  Rows_examined: 40
# Rows_affected: 0  Bytes_sent: 64
use site_one;
SET timestamp=1794489601;
SELECT * FROM `tabUser` WHERE name = 'a';
# User@Host: one[one] @ localhost []
# Thread_id: 56  Schema: site_one  QC_hit: No
# Query_time: 1.5  Lock_time: 0.0  Rows_sent: 1  Rows_examined: 10
SET timestamp=1794489602;
SELECT * FROM `tabUser` WHERE name = 'b';
/usr/sbin/mariadbd, Version: 11.8.3-MariaDB (MariaDB Server). started with:
# User@Host: two[two] @ localhost []
# Thread_id: 57  Schema: site_two  QC_hit: No
# Query_time: 1.1  Lock_time: 0.0  Rows_sent: 0  Rows_examined: 5
SET timestamp=1794489603;
DELETE FROM `tabLog`;
"""


def test_entries_group_by_normalized_query_and_filter_by_database(tmp_path: Path) -> None:
    path = tmp_path / "slow.log"
    path.write_text(LOG)

    [user, log] = SlowLogFile(path).get_top_queries()
    assert (user.database, user.calls, user.duration_seconds) == ("site_one", 2, 3.5)
    assert (user.rows_examined, user.rows_sent) == (50, 2)
    assert user.query == "SELECT * FROM `tabUser` WHERE name = ?;"
    assert user.example == "SELECT * FROM `tabUser` WHERE name = 'a';"
    assert log.query == "DELETE FROM `tabLog`;"
    assert [query.database for query in SlowLogFile(path).get_top_queries("site_two")] == ["site_two"]


def _entry(thread_id: int, query: str, timestamp: int = 1794489601) -> str:
    return (
        f"# User@Host: one[one] @ localhost []\n"
        f"# Thread_id: {thread_id}  Schema: site_one  QC_hit: No\n"
        f"# Query_time: 2.0  Lock_time: 0.0  Rows_sent: 1  Rows_examined: 40\n"
        f"use site_one;\n"
        f"SET timestamp={timestamp};\n"
        f"{query};\n"
    )


def _queries(entries) -> list[str]:
    return [entry.query for entry in entries]


def test_new_entries_continue_from_the_saved_offset(tmp_path: Path) -> None:
    path = tmp_path / "slow.log"
    path.write_text(_entry(1, "SELECT 1"))
    log = SlowLogFile(path)

    entries, position = log.get_new_entries(None, 1024)
    assert _queries(entries) == ["SELECT 1;"]
    assert position.offset == path.stat().st_size

    with path.open("a") as file:
        file.write(_entry(2, "SELECT 2"))
    entries, position = log.get_new_entries(position, 1024)
    assert _queries(entries) == ["SELECT 2;"]

    assert log.get_new_entries(position, 1024) == ([], position)


def test_entry_still_being_written_is_read_once_complete(tmp_path: Path) -> None:
    path = tmp_path / "slow.log"
    whole = _entry(1, "SELECT 1") + _entry(2, "SELECT 2")
    cut = whole.index("SET timestamp", len(_entry(1, "SELECT 1"))) + len("SET timestamp=1794489601;\n")
    path.write_text(whole[:cut])
    log = SlowLogFile(path)

    entries, position = log.get_new_entries(None, 1024)
    assert _queries(entries) == ["SELECT 1;"]
    assert position.offset == len(_entry(1, "SELECT 1"))

    path.write_text(whole)
    entries, _ = log.get_new_entries(position, 1024)
    assert _queries(entries) == ["SELECT 2;"]


def test_rotated_log_is_read_from_the_start(tmp_path: Path) -> None:
    path = tmp_path / "slow.log"
    path.write_text(_entry(1, "SELECT 1") * 3)
    _, position = SlowLogFile(path).get_new_entries(None, 4096)

    path.rename(tmp_path / "slow.log.1")
    path.write_text(_entry(2, "SELECT 2") * 5)
    entries, next_position = SlowLogFile(path).get_new_entries(position, 4096)

    assert _queries(entries) == ["SELECT 2;"] * 5
    assert next_position.inode != position.inode


def test_truncated_log_is_read_from_the_start(tmp_path: Path) -> None:
    path = tmp_path / "slow.log"
    path.write_text(_entry(1, "SELECT 1") * 3)
    _, position = SlowLogFile(path).get_new_entries(None, 4096)

    path.write_text(_entry(2, "SELECT 2"))
    entries, next_position = SlowLogFile(path).get_new_entries(position, 4096)

    assert _queries(entries) == ["SELECT 2;"]
    assert next_position.offset == path.stat().st_size


def test_backlog_is_read_in_bounded_chunks(tmp_path: Path) -> None:
    path = tmp_path / "slow.log"
    one = _entry(1, "SELECT 1")
    path.write_text(one * 10)
    log = SlowLogFile(path)
    _, position = log.get_new_entries(None, len(one))
    path.write_text(one * 10 + _entry(2, "SELECT 2") * 3)

    batches = []
    for _ in range(5):
        entries, position = log.get_new_entries(position, len(one) + 10)
        batches.append(len(entries))

    assert batches == [1, 1, 1, 0, 0]


def test_entry_longer_than_the_limit_keeps_its_start(tmp_path: Path) -> None:
    path = tmp_path / "slow.log"
    huge = _entry(1, "SELECT '" + "x" * 5000 + "'")
    path.write_text(huge + _entry(2, "SELECT 2"))
    position = SlowLogFile(path).get_new_entries(None, 100_000)[1]
    path.write_text(huge + _entry(2, "SELECT 2") + huge + _entry(3, "SELECT 3"))

    read = []
    for _ in range(8):
        entries, position = SlowLogFile(path).get_new_entries(position, 1024)
        read += _queries(entries)

    assert [query[:9] for query in read] == ["SELECT 'x", "SELECT 3;"]
    assert len(read[0]) < 1024
    assert position.offset == path.stat().st_size


def test_without_a_position_only_the_tail_is_read(tmp_path: Path) -> None:
    path = tmp_path / "slow.log"
    one = _entry(1, "SELECT 1")
    path.write_text(one * 100)

    entries, position = SlowLogFile(path).get_new_entries(None, len(one) * 2)

    assert len(entries) in (1, 2)
    assert position.offset == path.stat().st_size
