"""Issue #8 (O9): usage recording is best-effort and never blocks retrieval;
dropped rows produce a privacy-preserving diagnostic, and reports never claim
complete telemetry."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path

import pytest

from codesherpa import gain
from codesherpa.store.sqlite_store import SQLiteIndexStore

SECRET = "SECRET_zebraTango99 proprietary billing"


@pytest.fixture()
def store(tmp_path: Path):
    s = SQLiteIndexStore(tmp_path / "index.db")
    gain._pending_drops.clear()
    yield s
    s.close()
    gain._pending_drops.clear()


def _record(store, tool: str = "search_code") -> None:
    response = json.dumps({"query": SECRET, "results": [{"path": "secret/dir/billing.py"}]})
    gain.record_call(store, None, tool, {"query": SECRET, "budget_tokens": 900}, response, 12.5)


def _rows(store) -> int:
    return store.conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0]


class _WriteLockHeld:
    """Another connection holding the index write lock (a sync publishing)."""

    def __init__(self, db: Path) -> None:
        self.conn = sqlite3.connect(db, isolation_level=None)

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE")
        return self

    def __exit__(self, *exc):
        self.conn.execute("ROLLBACK")
        self.conn.close()


def test_busy_index_drops_the_row_quickly_with_a_private_diagnostic(store, caplog) -> None:
    with _WriteLockHeld(store.db_path):
        started = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="codesherpa.gain"):
            _record(store)  # must not raise, must not wait ~10 s
        assert time.monotonic() - started < 2.0
    assert _rows(store) == 0
    assert gain.pending_drops(store) == 1

    text = caplog.text
    assert "search_code" in text and "not recorded" in text and "lower bound" in text
    # privacy: the diagnostic carries the tool name and a count — nothing else
    for leaked in ("SECRET_zebraTango99", "proprietary", "billing", "secret/dir"):
        assert leaked not in text
    assert gain.query_hash(SECRET) not in text

    # the normal busy timeout is restored for everything else
    assert store.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 10000


def test_drops_are_persisted_with_the_next_recorded_call(store) -> None:
    with _WriteLockHeld(store.db_path):
        _record(store)
        _record(store, "get_definition")
    assert store.get_meta(gain.DROPPED_KEY) is None  # nothing could be written yet

    _record(store)  # the lock is free again
    assert _rows(store) == 1
    assert store.get_meta(gain.DROPPED_KEY) == "2"
    assert gain.pending_drops(store) == 0

    with _WriteLockHeld(store.db_path):
        _record(store)
    _record(store)
    assert store.get_meta(gain.DROPPED_KEY) == "3"  # accumulates
    assert _rows(store) == 2

    # the persisted diagnostic is a bare count
    assert store.conn.execute(
        "SELECT value FROM meta WHERE key = ?", (gain.DROPPED_KEY,)
    ).fetchone()[0] == "3"


def test_reports_say_totals_are_a_lower_bound_when_drops_are_known(store) -> None:
    with _WriteLockHeld(store.db_path):
        _record(store)
    _record(store)
    report = gain.usage_report(store.conn, None, "all time")
    assert report.total == 1 and report.dropped == 1
    for rendered in (gain.render_terminal(report), gain.render_html(report)):
        assert "at least 1 call(s) were NOT recorded" in rendered
        assert "lower bound" in rendered
        assert "SECRET_zebraTango99" not in rendered


def test_zero_drop_counter_is_never_presented_as_complete_telemetry(store) -> None:
    _record(store)
    report = gain.usage_report(store.conn, None, "all time")
    assert report.dropped == 0
    for rendered in (gain.render_terminal(report), gain.render_html(report)):
        assert "best-effort" in rendered
        assert "lower bound" in rendered
        assert "does not prove" in rendered
        assert "complete" not in rendered.lower().replace("does not prove", "")


def test_unpersisted_drops_are_lost_with_the_process_by_design(store) -> None:
    """Documented limitation: a zero persisted counter can coexist with
    drops — which is exactly why reports never claim completeness."""
    with _WriteLockHeld(store.db_path):
        _record(store)
    assert gain.pending_drops(store) == 1
    assert store.get_meta(gain.DROPPED_KEY) is None
    gain._pending_drops.clear()  # the process exits before its next call
    report = gain.usage_report(store.conn, None, "all time")
    assert report.dropped == 0
    assert "does not prove" in gain.completeness_note(report)


def test_recording_does_not_perturb_index_state(store) -> None:
    """usage rows and the drop counter are observational, not index state."""
    before = store.index_counts()
    with _WriteLockHeld(store.db_path):
        _record(store)
    _record(store)
    assert store.index_counts() == before
    assert store.generation() == 0
