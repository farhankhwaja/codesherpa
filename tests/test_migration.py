"""Issue #8 (F05 / R01): upgrading a damaged pre-#8 index, interrupted
repair, downgrade and re-upgrade.

``legacy_sync`` (tests/support/issue8.py) replays the pre-#8 publication
sequence — same store calls, same order, one commit each — so every partial
state the old implementation could leave behind is reproduced exactly.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from codesherpa.gitlayer.sync import sync
from codesherpa.store.sqlite_store import SQLiteIndexStore
from tests.support.issue8 import (
    FailOnce,
    clone_fixture,
    commit_files,
    generation,
    golden,
    head,
    legacy_sync,
    meta,
    py_module,
)


@pytest.fixture()
def env(miniproject: Path, tmp_path: Path):
    repo = clone_fixture(miniproject, tmp_path / "repo")
    db = tmp_path / "index.db"
    return repo, db, tmp_path


def _rebuild(repo: Path, tmp: Path, name: str = "rebuild.db") -> dict:
    target = tmp / name
    sync(repo, target)
    return golden(target)


def _change(repo: Path, tag: str) -> str:
    return commit_files(
        repo,
        {
            f"pyserver/mig_{tag}_a.py": py_module(f"mig_{tag}_a"),
            f"pyserver/mig_{tag}_b.py": (
                f"from pyserver.mig_{tag}_a import mig_{tag}_a_entry\n\n\n"
                f"def mig_{tag}_b_run() -> int:\n    return mig_{tag}_a_entry(1)\n"
            ),
        },
        f"migration change {tag}",
    )


def _make_chunkless(db: Path) -> str:
    """Strip one active non-empty blob of its chunks — exactly what a pre-#8
    sync interrupted between add_blob and add_chunks left behind."""
    conn = sqlite3.connect(db)
    try:
        blob = conn.execute(
            "SELECT b.blob_hash FROM blobs b JOIN chunks c ON c.blob_hash = b.blob_hash "
            "WHERE b.active = 1 AND b.size_bytes > 0 AND c.language = 'python' "
            "ORDER BY b.blob_hash LIMIT 1"
        ).fetchone()[0]
        ids = [r[0] for r in conn.execute("SELECT chunk_id FROM chunks WHERE blob_hash = ?", (blob,))]
        conn.executemany("DELETE FROM chunks_fts WHERE chunk_id = ?", [(i,) for i in ids])
        conn.execute("DELETE FROM chunks WHERE blob_hash = ?", (blob,))
        conn.commit()
        return blob
    finally:
        conn.close()


# ------------------------------------------------ upgrading damaged databases


def test_nonempty_blob_always_has_a_chunk(env) -> None:
    """The invariant the repair detection relies on (byte-exact partition)."""
    repo, db, _tmp = env
    sync(repo, db)
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            "SELECT b.blob_hash FROM blobs b WHERE b.size_bytes > 0 AND NOT EXISTS "
            "(SELECT 1 FROM chunks c WHERE c.blob_hash = b.blob_hash)"
        ).fetchall()
    finally:
        conn.close()
    assert rows == []


def test_chunkless_legacy_blob_is_repaired_and_published(env) -> None:
    repo, db, tmp = env
    sync(repo, db)
    before = generation(db)
    blob = _make_chunkless(db)
    assert golden(db) != _rebuild(repo, tmp)

    stats = sync(repo, db)

    assert stats.blobs_repaired == 1 and stats.blobs_indexed == 0
    assert golden(db) == _rebuild(repo, tmp, "rebuild2.db")
    store = SQLiteIndexStore(db)
    try:
        assert store.chunks_for_blob(blob)
        assert store.is_blob_active(blob)
        assert store.staged_blobs() == {}
    finally:
        store.close()
    assert generation(db) == before + 1  # readers saw a real change
    assert sync(repo, db).blobs_repaired == 0  # and it is stable


def test_interrupted_repair_leaves_the_published_view_untouched(env, monkeypatch) -> None:
    repo, db, tmp = env
    sync(repo, db)
    _make_chunkless(db)
    damaged_state, before = golden(db), generation(db)

    with monkeypatch.context() as patch:
        patch.setattr(
            SQLiteIndexStore, "publish_staged", FailOnce(SQLiteIndexStore.publish_staged)
        )
        with pytest.raises(RuntimeError, match="injected fault"):
            sync(repo, db)
    # nothing deleted, nothing half-repaired, no generation bump
    assert golden(db) == damaged_state
    assert generation(db) == before

    sync(repo, db)
    assert golden(db) == _rebuild(repo, tmp)
    assert generation(db) == before + 1


@pytest.mark.parametrize("window", ["blob", "activation", "files", "graph_delete", "symbols", "edges"])
def test_one_sync_recovers_every_interrupted_legacy_publication(env, window) -> None:
    """A pre-#8 binary crashed mid-publication (each of its commit windows);
    the first new-version sync must converge to the rebuild state."""
    repo, db, tmp = env
    legacy_sync(repo, db)  # a healthy legacy index at commit A
    _change(repo, "one")
    legacy_sync(repo, db, crash_after=window)

    stats = sync(repo, db)

    assert golden(db) == _rebuild(repo, tmp)
    assert meta(db, "last_sync_head") == head(repo)
    assert stats.generation_advanced is True
    assert sync(repo, db).generation_advanced is False


# ------------------------------------------------- downgrade and re-upgrade


def test_downgrade_then_reupgrade_converges(env) -> None:
    repo, db, tmp = env
    sync(repo, db)  # new version publishes generation G
    g = generation(db)

    _change(repo, "one")
    legacy_sync(repo, db)  # downgraded binary syncs normally...
    _change(repo, "two")
    legacy_sync(repo, db, crash_after="blob")  # ...then crashes (recreating D1)

    stats = sync(repo, db)  # re-upgraded

    assert stats.blobs_repaired == 1
    assert golden(db) == _rebuild(repo, tmp)
    assert generation(db) == g + 1
    assert sync(repo, db).generation_advanced is False


def test_legacy_publication_is_detected_even_with_staging_leftovers(env, monkeypatch) -> None:
    """Staged rows from a crashed new-version sync are invisible to the old
    binary (it indexes those blobs itself); re-upgrade reconciles them."""
    repo, db, tmp = env
    sync(repo, db)
    _change(repo, "one")
    with monkeypatch.context() as patch:
        patch.setattr(
            SQLiteIndexStore, "publish_staged", FailOnce(SQLiteIndexStore.publish_staged)
        )
        with pytest.raises(RuntimeError):
            sync(repo, db)

    legacy_sync(repo, db)  # downgrade: old binary completes the same sync
    assert golden(db) == _rebuild(repo, tmp)

    stats = sync(repo, db)  # re-upgrade
    assert stats.blobs_indexed == 0
    assert stats.generation_advanced is True  # a foreign publication happened
    store = SQLiteIndexStore(db)
    try:
        assert store.staged_blobs() == {}
    finally:
        store.close()
    assert golden(db) == _rebuild(repo, tmp, "rebuild2.db")


# ------------------------------------ R01: equal counts, different content


def _graph_counts(db: Path) -> tuple[int, int]:
    conn = sqlite3.connect(db)
    try:
        return (
            conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0],
        )
    finally:
        conn.close()


def test_equal_count_foreign_graph_rewrite_advances_the_generation(env) -> None:
    """R01. New version publishes generation G with graph A. A legacy writer
    then leaves a DIFFERENT graph with identical symbol and edge counts and
    stops before touching any sync metadata. Re-syncing the same commit must
    restore graph A *and* advance the generation — row counts cannot see
    this, only the stored graph's digest can."""
    repo, db, tmp = env
    sync(repo, db)
    g, state_a, counts_a = generation(db), golden(db), _graph_counts(db)
    head_a = meta(db, "last_sync_head")

    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "UPDATE symbols SET signature = 'def tampered()' WHERE node_id = "
            "(SELECT node_id FROM symbols ORDER BY node_id LIMIT 1)"
        )
        src, dst, kind = conn.execute(
            "SELECT src, dst, kind FROM edges ORDER BY src, dst, kind LIMIT 1"
        ).fetchone()
        conn.execute("DELETE FROM edges WHERE src = ? AND dst = ? AND kind = ?", (src, dst, kind))
        conn.execute("INSERT INTO edges(src, dst, kind) VALUES(?, ?, ?)", (src, "foreign:0:0:x", kind))
        conn.commit()
    finally:
        conn.close()
    assert _graph_counts(db) == counts_a  # identical counts...
    assert golden(db) != state_a  # ...different graph
    assert meta(db, "last_sync_head") == head_a  # metadata untouched

    stats = sync(repo, db)

    assert golden(db) == state_a
    assert stats.generation_advanced is True
    assert generation(db) == g + 1


def test_untouched_database_never_looks_foreign(env) -> None:
    repo, db, _tmp = env
    sync(repo, db)
    g = generation(db)
    for _ in range(3):
        assert sync(repo, db).generation_advanced is False
    assert generation(db) == g


def test_first_new_version_sync_over_a_legacy_index_starts_generations(env) -> None:
    repo, db, tmp = env
    legacy_sync(repo, db)
    assert meta(db, "publication_record") is None
    stats = sync(repo, db)
    assert stats.generation == 1 and stats.generation_advanced is True
    assert golden(db) == _rebuild(repo, tmp)
