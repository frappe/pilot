"""SlowQueryLog normalization, occurrence recording, and capping."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from pilot.core.database.slow_queries import (
    CURSOR_TEXT_LENGTH,
    MAX_RECORDS,
    QUERY_TEXT_LENGTH,
    SlowLogPosition,
    SlowQueryLog,
    normalize,
    slow_row_key,
)


def _row(sql: str, seconds: float, db: str = "site_db", started: str = "2026-01-01T00:00:00", thread_id: int = 1) -> dict:
    return {
        "db": db,
        "sql_text": sql,
        "query_time": seconds,
        "start_time": datetime.fromisoformat(started),
        "thread_id": thread_id,
    }


def test_normalize_strips_comments_and_literals() -> None:
    assert normalize("/* trace */ SELECT * FROM t WHERE a = 'x' AND b = 42") == "SELECT * FROM t WHERE a = ? AND b = ?"


def test_append_records_each_occurrence(tmp_path: Path) -> None:
    log = SlowQueryLog(tmp_path / "slow.json")
    log.append([
        _row("SELECT * FROM t WHERE id = 1 /* t-1 */", 1.0, started="2026-01-01T00:00:01"),
        _row("SELECT * FROM t WHERE id = 2 /* t-2 */", 3.0, started="2026-01-01T00:00:02"),
    ])

    records = log.records()
    assert len(records) == 2
    assert records[0]["query"] == "SELECT * FROM t WHERE id = ?"
    assert records[1]["query_time"] == 3.0
    assert log.watermark() == ("2026-01-01T00:00:02", "SELECT * FROM t WHERE id = 2 /* t-2 */", 1)


def test_append_separates_by_db(tmp_path: Path) -> None:
    log = SlowQueryLog(tmp_path / "slow.json")
    log.append([_row("SELECT 1", 1.0, db="a"), _row("SELECT 1", 1.0, db="b")])
    assert {r["db"] for r in log.records()} == {"a", "b"}


def test_append_is_defensively_idempotent_on_exact_repeats(tmp_path: Path) -> None:
    # The (start_time, sql_text, thread_id) keyset cursor makes true
    # re-delivery of an already-consumed row unlikely, but append() still
    # guards against it by content fingerprint (e.g. a driver that doesn't
    # report thread_id, so two identical queries at the same microsecond
    # both match the cursor value).
    log = SlowQueryLog(tmp_path / "slow.json")
    log.append([
        _row("SELECT 1", 1.0, started="2026-01-01T00:00:00"),
        _row("SELECT 2", 1.0, started="2026-01-01T00:00:00"),
    ])
    log.append([
        _row("SELECT 1", 1.0, started="2026-01-01T00:00:00"),
        _row("SELECT 2", 1.0, started="2026-01-01T00:00:00"),
        _row("SELECT 3", 1.0, started="2026-01-01T00:00:00"),
    ])

    records = log.records()
    assert sorted(r["query"] for r in records) == ["SELECT ?", "SELECT ?", "SELECT ?"]
    assert len(records) == 3  # exact repeats collapsed, the new row wasn't dropped


def test_identical_content_at_different_times_is_not_deduped(tmp_path: Path) -> None:
    log = SlowQueryLog(tmp_path / "slow.json")
    log.append([_row("SELECT SLEEP(2)", 2.0, started="2026-01-01T00:00:00")])
    log.append([_row("SELECT SLEEP(2)", 2.0, started="2026-01-01T00:00:05")])

    assert len(log.records()) == 2


def _cursor_key(row: dict) -> tuple:
    return slow_row_key(row)


def test_composite_cursor_makes_progress_past_a_tie_group_larger_than_one_batch(tmp_path: Path) -> None:
    """Simulates scan_slow_queries' (start_time, sql_text, thread_id) keyset
    pagination against an oversized group of rows sharing one start_time,
    batch size 2, to prove every row is reached with no stall or
    duplication - the scenario the position-based `since_count` approach
    couldn't handle."""
    all_rows = [_row(f"SELECT {i}", 1.0, started="2026-01-01T00:00:00", thread_id=i) for i in range(5)]
    all_rows.sort(key=_cursor_key)  # mysql.slow_log's ORDER BY sql_text ASC, thread_id ASC

    def fake_scan(since, limit):
        pool = [r for r in all_rows if since is None or _cursor_key(r) > since]
        return pool[:limit]

    log = SlowQueryLog(tmp_path / "slow.json")
    for _ in range(len(all_rows)):  # one poll per batch, worst case one row of progress each
        batch = fake_scan(log.watermark(), limit=2)
        if not batch:
            break
        log.append(batch)

    records = log.records()
    assert len(records) == 5  # every row reached, none stalled on or dropped
    assert len({r["fp"] for r in records}) == 5  # each is a distinct row, none duplicated


def test_composite_cursor_breaks_ties_across_different_dbs(tmp_path: Path) -> None:
    """The scenario Greptile flagged: the same query text at the exact same
    start_time, but against different dbs (different thread_id too, as two
    separate connections). sql_text alone would tie; thread_id breaks it."""
    all_rows = [
        _row("SELECT SLEEP(1)", 1.0, db="site_a", started="2026-01-01T00:00:00", thread_id=1),
        _row("SELECT SLEEP(1)", 1.0, db="site_b", started="2026-01-01T00:00:00", thread_id=2),
    ]
    all_rows.sort(key=_cursor_key)

    def fake_scan(since, limit):
        pool = [r for r in all_rows if since is None or _cursor_key(r) > since]
        return pool[:limit]

    log = SlowQueryLog(tmp_path / "slow.json")
    for _ in range(len(all_rows)):
        batch = fake_scan(log.watermark(), limit=1)
        if not batch:
            break
        log.append(batch)

    assert {r["db"] for r in log.records()} == {"site_a", "site_b"}


def test_records_sorted_and_capped_to_max_records(tmp_path: Path) -> None:
    log = SlowQueryLog(tmp_path / "slow.json")
    rows = [
        _row(f"SELECT * FROM t{i}", 1.0, started=f"2026-01-01T00:{i % 60:02d}:00")
        for i in range(MAX_RECORDS + 10)
    ]
    log.append(rows)
    records = log.records()
    assert len(records) == MAX_RECORDS
    assert records == sorted(records, key=lambda r: r["time"])


def test_watermark_keeps_only_a_prefix_of_sql_text(tmp_path: Path) -> None:
    log = SlowQueryLog(tmp_path / "slow.json")
    log.append([_row("SELECT " + "x" * 100_000, 30.0)])

    assert len(log.watermark()[1]) == CURSOR_TEXT_LENGTH
    saved = json.loads((tmp_path / "slow.json").read_text())
    assert len(saved["watermark"]["sql_text"]) == CURSOR_TEXT_LENGTH


def test_stored_query_text_is_truncated(tmp_path: Path) -> None:
    log = SlowQueryLog(tmp_path / "slow.json")
    log.append([_row("SELECT * FROM t WHERE name IN (" + "a, " * 100_000 + "b)", 30.0)])

    assert len(log.records()[0]["query"]) == QUERY_TEXT_LENGTH


def test_old_file_with_full_text_still_loads_and_shrinks(tmp_path: Path) -> None:
    path = tmp_path / "slow.json"
    long_text = "SELECT " + "x" * 100_000
    path.write_text(
        json.dumps({
            "watermark": {"time": "2026-01-01T00:00:00", "sql_text": long_text, "thread_id": 7},
            "records": [{"time": "2026-01-01T00:00:00", "db": "a", "query": long_text, "query_time": 3.0, "fp": "f"}],
        })
    )

    log = SlowQueryLog(path)
    assert log.watermark() == ("2026-01-01T00:00:00", long_text[:CURSOR_TEXT_LENGTH], 7)

    log.append([_row("SELECT 1", 1.0, started="2026-01-01T00:00:01")])
    assert [len(r["query"]) for r in SlowQueryLog(path).records()] == [QUERY_TEXT_LENGTH, len("SELECT ?")]


def test_failed_write_keeps_the_previous_file(tmp_path: Path) -> None:
    path = tmp_path / "slow.json"
    SlowQueryLog(path).append([_row("SELECT 1", 1.0, started="2026-01-01T00:00:00")])
    before = path.read_text()

    with patch("pilot.internal.atomic_file.os.fsync", side_effect=OSError("disk full")), pytest.raises(OSError):
        SlowQueryLog(path).append([_row("SELECT 2", 1.0, started="2026-01-01T00:00:01")])

    assert path.read_text() == before
    assert sorted(p.name for p in tmp_path.iterdir() if not p.name.endswith(".lock")) == ["slow.json"]


def test_one_collect_reads_the_file_once(tmp_path: Path) -> None:
    path = tmp_path / "slow.json"
    SlowQueryLog(path).append([_row("SELECT 1", 1.0, started="2026-01-01T00:00:00")])

    log = SlowQueryLog(path)
    with patch.object(Path, "read_text", autospec=True, side_effect=Path.read_text) as read_text:
        assert log.watermark() is not None
        log.append([_row("SELECT 2", 1.0, started="2026-01-01T00:00:01")])

    assert read_text.call_count == 1
    assert len(log.records()) == 2


def test_cursor_reaches_rows_that_share_a_long_prefix(tmp_path: Path) -> None:
    """Rows at one start_time whose sql_text differs only after the cursor
    prefix are told apart by thread_id, so batches of one still reach each
    row exactly once."""
    prefix = "SELECT " + "x" * CURSOR_TEXT_LENGTH
    all_rows = [_row(f"{prefix} {i}", 1.0, started="2026-01-01T00:00:00", thread_id=i) for i in range(4)]
    all_rows.sort(key=_cursor_key)

    def fake_scan(since, limit):
        pool = [r for r in all_rows if since is None or _cursor_key(r) > since]
        return pool[:limit]

    log = SlowQueryLog(tmp_path / "slow.json")
    for _ in range(len(all_rows) + 1):
        batch = fake_scan(log.watermark(), limit=1)
        if not batch:
            break
        log.append(batch)

    records = log.records()
    assert len(records) == 4
    assert len({r["fp"] for r in records}) == 4


def test_file_position_is_saved_with_the_records(tmp_path: Path) -> None:
    path = tmp_path / "slow.json"
    SlowQueryLog(path).append([_row("SELECT 1", 1.0)], SlowLogPosition(inode=7, offset=120))

    assert SlowQueryLog(path).position == SlowLogPosition(inode=7, offset=120)

    SlowQueryLog(path).append([], SlowLogPosition(inode=7, offset=300))
    assert SlowQueryLog(path).position == SlowLogPosition(inode=7, offset=300)
    assert len(SlowQueryLog(path).records()) == 1


def test_old_file_without_a_position_has_none(tmp_path: Path) -> None:
    path = tmp_path / "slow.json"
    path.write_text(json.dumps({"watermark": None, "records": []}))

    assert SlowQueryLog(path).position is None
