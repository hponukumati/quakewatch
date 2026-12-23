"""End-to-end runs of the CLI on offline sources."""

from __future__ import annotations

import sqlite3
import time

import pytest

from quakewatch import dashboard, pipeline
from quakewatch.errors import FetchError

HOSTILE_ID = "x'); DROP TABLE quakes;--"


@pytest.fixture
def paths(tmp_path):
    return tmp_path / "data" / "quakes.db", tmp_path / "site"


def cli(db, out, source="sample", window="day") -> int:
    return pipeline.main(
        ["--source", source, "--window", window, "--db", str(db), "--out", str(out)]
    )


def query(db, sql: str, *params) -> list[tuple]:
    with sqlite3.connect(db) as conn:
        return conn.execute(sql, params).fetchall()


def test_sample_run_end_to_end(paths):
    db, out = paths
    assert cli(db, out) == 0

    assert {p.name for p in out.iterdir()} == dashboard.SITE_FILES  # no database, no logs
    assert query(db, "SELECT COUNT(*) FROM quakes") == [(35,)]
    assert query(db, "SELECT status, total, accepted, rejected FROM runs") == [
        ("success", 39, 35, 4)
    ]
    assert query(db, "SELECT id FROM quakes WHERE id = ?", HOSTILE_ID) == [(HOSTILE_ID,)]


def test_hostile_feed_strings_render_inert(paths, assert_inert_page):
    """The XSS regression test: hostile `place` text from the feed, through the full pipeline."""
    db, out = paths
    assert cli(db, out) == 0
    page = (out / "index.html").read_text(encoding="utf-8")
    figures = (out / "figures.js").read_text(encoding="utf-8")

    assert_inert_page(page)
    assert "<script>alert" not in page
    assert "<img" not in page
    # The M7.2 hostile event is the largest, so it lands in a header tile, escaped.
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    for needle in ("<script", "<img", "onerror=alert(1)>"):
        assert needle not in figures.lower()
    assert '\\"&gt;&lt;img src=x onerror=alert(1)&gt;' in figures  # JSON-escaped quote
    # Control and bidi characters were stripped before storage.
    assert query(db, "SELECT place FROM quakes WHERE id = 'qw0033'") == [
        ("12 km N of Test [31m Town , CA",)
    ]


def test_rerun_is_idempotent(paths):
    db, out = paths
    assert cli(db, out) == 0
    assert cli(db, out) == 0
    assert query(db, "SELECT COUNT(*) FROM quakes") == [(35,)]
    assert query(db, "SELECT COUNT(*) FROM runs WHERE status = 'success'") == [(2,)]


def test_too_many_rejections_fail_without_publishing(paths, monkeypatch, make_feature):
    db, out = paths
    features = [make_feature(f"g{i}") for i in range(3)] + [
        make_feature(f"b{i}", mag=99) for i in range(2)
    ]
    monkeypatch.setitem(
        pipeline.SOURCES,
        "sample",
        lambda window: {"type": "FeatureCollection", "features": features},
    )
    assert cli(db, out) == 1
    assert not out.exists()
    assert query(db, "SELECT COUNT(*) FROM quakes") == [(0,)]
    status, error = query(db, "SELECT status, error FROM runs")[0]
    assert status == "failed"
    assert error.startswith("DataQualityError: 2/5 rows rejected (40%)")


@pytest.fixture
def serve(monkeypatch):
    """Make the sample source return the given features."""

    def _serve(features):
        feed = {"type": "FeatureCollection", "features": features}
        monkeypatch.setitem(pipeline.SOURCES, "sample", lambda window: feed)

    return _serve


@pytest.fixture
def recent(make_feature):
    """Twenty events, one per hour, ending an hour ago. Overrides apply to all of them."""
    hour_ago = int(time.time() * 1000) - 3_600_000

    def _recent(**overrides):
        return [
            make_feature(f"e{i}", time=hour_ago - i * 3_600_000, **overrides) for i in range(20)
        ]

    return _recent


def test_withdrawn_event_is_removed_but_older_history_is_kept(paths, serve, recent, make_feature):
    db, out = paths
    serve([*recent(), make_feature("before-window", time=1_700_000_000_000)])
    assert cli(db, out, window="month") == 0
    serve([feature for feature in recent() if feature["id"] != "e5"])
    assert cli(db, out, window="month") == 0
    stored = {row[0] for row in query(db, "SELECT id FROM quakes")}
    assert "e5" not in stored
    assert len(stored) == 20
    assert "before-window" in stored


def test_event_that_now_fails_validation_keeps_its_stored_copy(paths, serve, recent):
    db, out = paths
    serve(recent())
    assert cli(db, out, window="month") == 0
    broken = recent()
    broken[5]["properties"]["mag"] = None
    serve(broken)
    assert cli(db, out, window="month") == 0
    assert query(db, "SELECT mag FROM quakes WHERE id = 'e5'") == [(4.2,)]


def test_bogus_old_event_does_not_expose_history(paths, serve, recent, make_feature):
    db, out = paths
    serve([*recent(), make_feature("before-window", time=1_700_000_000_000)])
    assert cli(db, out, window="month") == 0
    serve([*recent(), make_feature("bogus", time=0)])  # would stretch the period to 1970
    assert cli(db, out, window="month") == 0
    assert query(db, "SELECT COUNT(*) FROM quakes WHERE id = 'before-window'") == [(1,)]


def test_truncated_feed_fails_without_publishing(paths, serve, recent):
    db, out = paths
    serve(recent())
    assert cli(db, out, window="month") == 0
    page = (out / "index.html").read_bytes()
    features = recent()
    serve(features[:5] + features[15:])
    assert cli(db, out, window="month") == 1
    assert (out / "index.html").read_bytes() == page
    assert query(db, "SELECT COUNT(*) FROM quakes") == [(20,)]
    assert query(db, "SELECT error FROM runs WHERE status = 'failed'")[0][0].startswith(
        "DataQualityError: 10/20 stored events are missing"
    )


def test_quarry_blast_is_stored_but_not_shown(paths, serve, recent, make_feature):
    db, out = paths
    blast = make_feature("blast", mag=9.1, place="Quarry, CA", event_type="quarry blast")
    serve([*recent(), blast])
    assert cli(db, out, window="month") == 0
    assert query(db, "SELECT COUNT(*) FROM quakes") == [(21,)]
    page = (out / "index.html").read_text(encoding="utf-8")
    assert ">20</span>" in page  # earthquakes stored
    assert "M9.1" not in page


def test_empty_feed_fails(paths, monkeypatch):
    db, out = paths
    monkeypatch.setitem(
        pipeline.SOURCES, "sample", lambda window: {"type": "FeatureCollection", "features": []}
    )
    assert cli(db, out) == 1
    assert not out.exists()


def test_fetch_failure_fails_without_publishing(paths, monkeypatch):
    db, out = paths

    def broken(window):
        raise FetchError("giving up after 3 attempts")

    monkeypatch.setitem(pipeline.SOURCES, "usgs", broken)
    assert cli(db, out, source="usgs") == 1
    assert not out.exists()
    assert query(db, "SELECT status FROM runs") == [("failed",)]


def test_database_inside_output_dir_is_refused(tmp_path):
    out = tmp_path / "site"
    assert cli(out / "quakes.db", out) == 1
    assert not out.exists()


def test_unknown_source_is_a_usage_error(paths):
    db, out = paths
    with pytest.raises(SystemExit) as excinfo:
        cli(db, out, source="evil")
    assert excinfo.value.code == 2
