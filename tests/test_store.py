from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import pytest

from quakewatch import store
from quakewatch.errors import DataQualityError, FetchError
from quakewatch.transform import QualityReport, transform

HOSTILE_ID = "x'); DROP TABLE quakes;--"
DETAIL_COLUMNS = {"event_type", "status", "mag_type"}


@pytest.fixture
def conn(tmp_path):
    connection = store.connect(tmp_path / "data" / "quakes.db")
    yield connection
    connection.close()


def events_from(*features):
    events, _ = transform(features)
    return events


def count(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM quakes").fetchone()[0]


def tables(conn) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_upsert_is_idempotent(conn, make_feature):
    events = events_from(make_feature("a"), make_feature("b"))
    store.upsert(conn, events)
    store.upsert(conn, events)
    assert count(conn) == 2


def test_revised_magnitude_updates_row(conn, make_feature):
    store.upsert(conn, events_from(make_feature("a", mag=4.0, updated=1_790_000_000_000)))
    store.upsert(conn, events_from(make_feature("a", mag=4.3, updated=1_790_000_100_000)))
    assert conn.execute("SELECT mag FROM quakes WHERE id = ?", ("a",)).fetchall() == [(4.3,)]


def test_stale_copy_does_not_overwrite_newer_revision(conn, make_feature):
    store.upsert(conn, events_from(make_feature("a", mag=4.3, updated=1_790_000_100_000)))
    store.upsert(conn, events_from(make_feature("a", mag=4.0, updated=1_790_000_000_000)))
    assert conn.execute("SELECT mag FROM quakes WHERE id = ?", ("a",)).fetchone() == (4.3,)


def test_sql_injection_in_id_is_stored_as_plain_text(conn, make_feature):
    store.upsert(conn, events_from(make_feature("safe1")))
    store.upsert(conn, events_from(make_feature(HOSTILE_ID), make_feature("safe2")))
    assert {"quakes", "runs"} <= tables(conn)
    assert count(conn) == 3
    stored = conn.execute("SELECT id FROM quakes WHERE id = ?", (HOSTILE_ID,)).fetchone()
    assert stored == (HOSTILE_ID,)


def test_time_index_exists(conn):
    indexes = {row[1] for row in conn.execute("PRAGMA index_list(quakes)")}
    assert "idx_quakes_time" in indexes


def test_untrusted_schema_is_disabled(conn):
    assert conn.execute("PRAGMA trusted_schema").fetchone() == (0,)


# --- Events USGS withdrew -----------------------------------------------------------------


def stored_ids(conn) -> set[str]:
    return {row[0] for row in conn.execute("SELECT id FROM quakes")}


@pytest.fixture
def history(conn, make_feature):
    """Twenty events e0..e19 at times 1000..1019."""
    with conn:
        store.upsert(conn, events_from(*(make_feature(f"e{i}", time=1000 + i) for i in range(20))))
    return conn


def test_withdrawn_event_is_removed(history):
    listed = [f"e{i}" for i in range(20) if i != 7]
    assert store.remove_withdrawn(history, listed, 1000, 1019) == 1
    assert stored_ids(history) == set(listed)


def test_events_outside_the_period_are_kept(history):
    # The feed covers 1005..1015, so nothing it says applies to the other events.
    listed = [f"e{i}" for i in range(5, 16)]
    assert store.remove_withdrawn(history, listed, 1005, 1015) == 0
    assert count(history) == 20


def test_removal_limit_is_inclusive(history):
    listed = [f"e{i}" for i in range(2, 20)]
    assert store.remove_withdrawn(history, listed, 1000, 1019) == 2  # exactly 10%


def test_too_many_missing_events_roll_everything_back(history, make_feature):
    listed = [f"e{i}" for i in range(3, 20)] + ["new"]
    with pytest.raises(DataQualityError, match="3/21 stored events are missing"), history:
        store.upsert(history, events_from(make_feature("new", time=1010)))
        store.remove_withdrawn(history, listed, 1000, 1019)
    assert stored_ids(history) == {f"e{i}" for i in range(20)}  # "new" was rolled back too


def test_hostile_listed_ids_are_only_data(history):
    listed = [f"e{i}" for i in range(20)] + [HOSTILE_ID, '"]', "e1' OR '1'='1"]
    assert store.remove_withdrawn(history, listed, 1000, 1019) == 0
    assert count(history) == 20


# --- Migration of a database restored from the CI cache ------------------------------------


@pytest.fixture
def old_db(tmp_path):
    """A database as the first release wrote it: no detail columns, user_version 0."""
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(store.SCHEMA)
        conn.execute(
            "INSERT INTO quakes VALUES ('old1', 1000, 1000, 4.5, 'A, CA', 'CA', 'light', 1, 2, 3)"
        )
    conn.close()
    return path


def columns(conn) -> set[str]:
    return {row[1] for row in conn.execute("PRAGMA table_info(quakes)")}


def test_old_database_is_migrated_without_losing_rows(old_db, make_feature):
    conn = store.connect(old_db)
    assert columns(conn) >= DETAIL_COLUMNS
    row = conn.execute("SELECT id, mag, event_type, status, mag_type FROM quakes").fetchall()
    assert row == [("old1", 4.5, None, None, None)]
    store.upsert(conn, events_from(make_feature("new1", event_type="explosion")))
    assert conn.execute("SELECT event_type FROM quakes WHERE id = 'new1'").fetchone() == (
        "explosion",
    )
    conn.close()


def test_migrating_twice_changes_nothing(old_db):
    store.connect(old_db).close()
    conn = store.connect(old_db)
    assert conn.execute("PRAGMA user_version").fetchone() == (len(store.MIGRATIONS),)
    assert count(conn) == 1
    conn.close()


def test_failed_migration_leaves_the_database_unchanged(old_db, monkeypatch):
    broken = store.MIGRATIONS[0].replace("PRAGMA user_version = 1;", "SELECT * FROM missing;")
    monkeypatch.setattr(store, "MIGRATIONS", (broken,))
    with pytest.raises(sqlite3.OperationalError):
        store.connect(old_db)
    with sqlite3.connect(old_db) as conn:
        assert not columns(conn) & DETAIL_COLUMNS
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
    conn.close()


def test_missing_depth_is_stored_as_null(conn, make_feature):
    feature = make_feature("a")
    feature["geometry"]["coordinates"] = [-118.0, 35.0]
    store.upsert(conn, events_from(feature))
    assert conn.execute("SELECT depth_km FROM quakes").fetchone() == (None,)


def test_load_earthquakes_round_trip(conn, make_feature):
    store.upsert(conn, events_from(make_feature("b", time=2_000), make_feature("a", time=1_000)))
    loaded = store.load_earthquakes(conn)
    assert loaded["id"].tolist() == ["a", "b"]  # ordered by time
    assert list(loaded.columns)[:3] == ["id", "time_ms", "updated_ms"]


def test_only_earthquakes_and_unknown_types_are_loaded(conn, make_feature):
    types = ["earthquake", "quarry blast", "explosion", "ice quake", None]
    store.upsert(conn, events_from(*(make_feature(str(t), event_type=t) for t in types)))
    assert count(conn) == 5  # everything is stored
    assert set(store.load_earthquakes(conn)["id"]) == {"earthquake", "None"}


def test_record_run_logs_success_and_failure(conn):
    report = QualityReport(total=10, accepted=9)
    report.reasons["missing_field"] = 1
    started = datetime(2026, 11, 15, tzinfo=UTC)
    store.record_run(conn, started, "sample", "day", report)
    store.record_run(conn, started, "usgs", "week", QualityReport(), error=FetchError("timeout"))
    rows = conn.execute(
        "SELECT source, feed_window, status, total, accepted, rejected, reasons, error FROM runs"
    ).fetchall()
    assert rows[0][:6] == ("sample", "day", "success", 10, 9, 1)
    assert json.loads(rows[0][6]) == {"missing_field": 1}
    assert rows[1][2] == "failed"
    assert rows[1][7] == "FetchError: timeout"
