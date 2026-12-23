"""SQLite persistence.

Every statement is a constant string with ? or :name placeholders; no SQL is built from data.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from quakewatch.errors import DataQualityError
from quakewatch.transform import COLUMNS, QualityReport

# In the 30 days to 2026-12-22 USGS deleted 279 of about 10,800 events (3%); merged ids come on
# top. A single run that removes far more than that has probably read a truncated feed.
MAX_WITHDRAWN_RATIO = 0.10

# The original tables. Later changes go in MIGRATIONS, never here: CREATE TABLE IF NOT EXISTS
# does nothing to the database restored from the CI cache.
SCHEMA = """
CREATE TABLE IF NOT EXISTS quakes (
    id          TEXT PRIMARY KEY,
    time_ms     INTEGER NOT NULL,
    updated_ms  INTEGER NOT NULL,
    mag         REAL NOT NULL,
    place       TEXT NOT NULL,
    region      TEXT NOT NULL,
    mag_class   TEXT NOT NULL,
    latitude    REAL NOT NULL,
    longitude   REAL NOT NULL,
    depth_km    REAL
);
CREATE INDEX IF NOT EXISTS idx_quakes_time ON quakes (time_ms);
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    source      TEXT NOT NULL,
    feed_window TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('success', 'failed')),
    total       INTEGER NOT NULL,
    accepted    INTEGER NOT NULL,
    rejected    INTEGER NOT NULL,
    reasons     TEXT NOT NULL,  -- JSON object: drop reason -> count
    error       TEXT
);
"""

# Applied in order; PRAGMA user_version counts how many a database already has. New columns are
# NULL ("unknown") for events that left the feed before the column existed.
MIGRATIONS = (
    """
    BEGIN;
    ALTER TABLE quakes ADD COLUMN event_type TEXT;
    ALTER TABLE quakes ADD COLUMN status TEXT;
    ALTER TABLE quakes ADD COLUMN mag_type TEXT;
    PRAGMA user_version = 1;
    COMMIT;
    """,
)

# Revisions (same id, newer `updated`) replace the stored row; stale copies are ignored.
UPSERT = """
INSERT INTO quakes (id, time_ms, updated_ms, mag, place, region, mag_class,
                    latitude, longitude, depth_km, event_type, status, mag_type)
VALUES (:id, :time_ms, :updated_ms, :mag, :place, :region, :mag_class,
        :latitude, :longitude, :depth_km, :event_type, :status, :mag_type)
ON CONFLICT (id) DO UPDATE SET
    time_ms = excluded.time_ms, updated_ms = excluded.updated_ms, mag = excluded.mag,
    place = excluded.place, region = excluded.region, mag_class = excluded.mag_class,
    latitude = excluded.latitude, longitude = excluded.longitude, depth_km = excluded.depth_km,
    event_type = excluded.event_type, status = excluded.status, mag_type = excluded.mag_type
WHERE excluded.updated_ms >= quakes.updated_ms
"""

# USGS withdraws events and merges duplicates under one id; the other ids leave the feed.
COUNT_BETWEEN = "SELECT COUNT(*) FROM quakes WHERE time_ms BETWEEN ? AND ?"
DELETE_WITHDRAWN = """
DELETE FROM quakes
WHERE time_ms BETWEEN ? AND ? AND id NOT IN (SELECT value FROM json_each(?))
"""

INSERT_RUN = """
INSERT INTO runs (started_at, finished_at, source, feed_window, status,
                  total, accepted, rejected, reasons, error)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

# The feed also lists quarry blasts, explosions and ice quakes. Rows with an unknown type are
# from before it was stored; they count, because over 98% of the feed is earthquakes.
SELECT_EARTHQUAKES = """
SELECT id, time_ms, updated_ms, mag, place, region, mag_class, latitude, longitude, depth_km
FROM quakes WHERE event_type IS NULL OR event_type = 'earthquake' ORDER BY time_ms
"""


def connect(path: Path) -> sqlite3.Connection:
    """Open or create the database and bring it up to the current schema.

    The file may come back from a CI cache, so it is treated as untrusted: with
    trusted_schema OFF, views and triggers inside it cannot call functions with side effects.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA trusted_schema = OFF")
    conn.executescript(SCHEMA)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    for migration in MIGRATIONS[version:]:
        conn.executescript(migration)
    return conn


def upsert(conn: sqlite3.Connection, events: pd.DataFrame) -> int:
    """Insert or update events; re-running with the same data is a no-op. The caller commits."""
    frame = events[COLUMNS]
    rows = frame.astype(object).where(frame.notna(), None).to_dict("records")
    conn.executemany(UPSERT, rows)
    return len(rows)


def remove_withdrawn(
    conn: sqlite3.Connection, listed_ids: list[str], since_ms: int, until_ms: int
) -> int:
    """Delete stored events in a period the feed covers but no longer lists. The caller commits.

    Raises DataQualityError if that is more than MAX_WITHDRAWN_RATIO of the period's events, so
    the caller's transaction rolls back.
    """
    period = (since_ms, until_ms)
    stored = conn.execute(COUNT_BETWEEN, period).fetchone()[0]
    removed = conn.execute(DELETE_WITHDRAWN, (*period, json.dumps(listed_ids))).rowcount
    if removed > stored * MAX_WITHDRAWN_RATIO:
        raise DataQualityError(
            f"{removed}/{stored} stored events are missing from the feed, over the "
            f"{MAX_WITHDRAWN_RATIO:.0%} limit; the feed may be truncated"
        )
    return removed


def record_run(
    conn: sqlite3.Connection,
    started_at: datetime,
    source: str,
    window: str,
    report: QualityReport,
    error: BaseException | None = None,
) -> None:
    """Append one row to the runs log."""
    message = None if error is None else f"{type(error).__name__}: {error}"[:500]
    with conn:
        conn.execute(
            INSERT_RUN,
            (
                started_at.isoformat(),
                datetime.now(UTC).isoformat(),
                source,
                window,
                "failed" if error else "success",
                report.total,
                report.accepted,
                report.rejected,
                json.dumps(report.to_dict()["reasons"]),
                message,
            ),
        )


def load_earthquakes(conn: sqlite3.Connection) -> pd.DataFrame:
    return pd.read_sql_query(SELECT_EARTHQUAKES, conn)
