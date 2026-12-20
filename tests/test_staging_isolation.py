"""Issue #8 (F01 / R04): staged, unpublished blobs must not influence the
published index in any observable way — result sets, BM25 *scores*, lookups,
counts — and a failed sync must leave ranking exactly as it was.

Score expectations are deliberately split (R04):

* before publication and after a failure: IDENTICAL ranked ids and scores;
* after a retry: equal to an UNINTERRUPTED sync from the same published
  database (same FTS corpus history);
* equality with a FRESH REBUILD is asserted only where the incremental
  database never held a since-deactivated blob. In general a rebuild may
  score differently, because previously published inactive blobs still count
  in FTS5 corpus statistics — existing behaviour, deferred to issue #12.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from codesherpa.gitlayer.sync import sync
from codesherpa.store.sqlite_store import SQLiteIndexStore
from tests.support.issue8 import (
    FailOnce,
    bm25,
    bm25_ranked,
    clone_fixture,
    commit_files,
    copy_db,
    golden,
    py_module,
)


@pytest.fixture()
def env(miniproject: Path, tmp_path: Path):
    repo = clone_fixture(miniproject, tmp_path / "repo")
    db = tmp_path / "index.db"
    sync(repo, db)
    return repo, db, tmp_path


def _add_commit(repo: Path, tag: str = "b") -> None:
    commit_files(
        repo,
        {
            f"pyserver/stage_{tag}_one.py": py_module(f"stage_{tag}_one", "alpha"),
            f"pyserver/stage_{tag}_two.py": py_module(f"stage_{tag}_two", "retry"),
            f"webapp/src/stage_{tag}.ts": (
                f"// retry logic for http requests ({tag})\n"
                f"export function stage{tag.upper()}Retry(n: number): number {{\n"
                "  return n + 1;\n}\n"
            ),
        },
        f"add staged files {tag}",
    )


def _staged(db: Path) -> tuple[dict, list[str]]:
    store = SQLiteIndexStore(db)
    try:
        blobs = store.staged_blobs()
        chunk_ids = [
            row[0] for row in store.conn.execute("SELECT chunk_id FROM staged_chunks")
        ]
        return blobs, chunk_ids
    finally:
        store.close()


def test_staged_blobs_are_invisible_and_do_not_move_scores(env, monkeypatch) -> None:
    repo, db, _tmp = env
    ranked_before = bm25_ranked(db)
    state_before = golden(db)
    store = SQLiteIndexStore(db)
    counts_before = store.index_counts()["published"]
    store.close()

    _add_commit(repo)
    # everything gets staged, then publication fails
    monkeypatch.setattr(
        SQLiteIndexStore, "publish_staged", FailOnce(SQLiteIndexStore.publish_staged)
    )
    with pytest.raises(RuntimeError, match="injected fault"):
        sync(repo, db)

    staged_blobs, staged_chunk_ids = _staged(db)
    assert len(staged_blobs) == 3 and staged_chunk_ids

    # ranked ids AND scores are bit-identical while the blobs sit staged
    assert bm25_ranked(db) == ranked_before
    assert golden(db) == state_before

    store = SQLiteIndexStore(db)
    try:
        for blob_hash in staged_blobs:
            assert not store.has_blob(blob_hash)
            assert store.chunks_for_blob(blob_hash) == []
        for chunk_id in staged_chunk_ids:
            assert store.get_chunk(chunk_id) is None
        counts = store.index_counts()
        assert counts["published"] == counts_before
        assert counts["cache"]["staged_blobs"] == 3
    finally:
        store.close()


def test_stage_failure_midway_leaves_ranking_untouched(env, monkeypatch) -> None:
    repo, db, _tmp = env
    ranked_before = bm25_ranked(db)
    _add_commit(repo)
    monkeypatch.setattr(
        SQLiteIndexStore, "stage_blob", FailOnce(SQLiteIndexStore.stage_blob, nth=2)
    )
    with pytest.raises(RuntimeError, match="injected fault"):
        sync(repo, db)
    assert len(_staged(db)[0]) == 1  # one blob staged before the fault
    assert bm25_ranked(db) == ranked_before


def test_retry_equals_uninterrupted_sync_from_same_published_db(env, monkeypatch) -> None:
    repo, db, tmp = env
    _add_commit(repo)
    uninterrupted = copy_db(db, tmp / "uninterrupted" / "index.db")
    sync(repo, uninterrupted)

    with monkeypatch.context() as patch:
        patch.setattr(
            SQLiteIndexStore, "publish_staged", FailOnce(SQLiteIndexStore.publish_staged)
        )
        with pytest.raises(RuntimeError):
            sync(repo, db)
    stats = sync(repo, db)  # the retry reuses what was staged
    assert stats.blobs_indexed == 3

    assert bm25_ranked(db) == bm25_ranked(uninterrupted)
    assert golden(db) == golden(uninterrupted)
    assert _staged(db) == ({}, [])  # staging is empty after a publish


def test_rebuild_scores_equal_only_with_equivalent_fts_history(env) -> None:
    """Additive-only history: the incremental DB never held a blob that was
    later deactivated, so its FTS corpus equals a rebuild's and scores match.
    (No general rebuild-score claim is made — see the module docstring.)"""
    repo, db, tmp = env
    _add_commit(repo)
    sync(repo, db)
    store = SQLiteIndexStore(db)
    try:
        counts = store.index_counts()
    finally:
        store.close()
    assert counts["published"]["blobs"] == counts["cache"]["blobs"]  # precondition

    rebuild = tmp / "rebuild.db"
    sync(repo, rebuild)
    incremental_scores, rebuild_scores = bm25(db), bm25(rebuild)
    for inc, reb in zip(incremental_scores, rebuild_scores):
        assert inc.keys() == reb.keys()
        for chunk_id, score in inc.items():
            assert score == pytest.approx(reb[chunk_id], rel=1e-9, abs=1e-12)
    assert golden(db) == golden(rebuild)


def test_abandoned_staging_rows_are_reconciled_on_the_next_sync(env, monkeypatch) -> None:
    repo, db, tmp = env
    _add_commit(repo)
    with monkeypatch.context() as patch:
        patch.setattr(
            SQLiteIndexStore, "publish_staged", FailOnce(SQLiteIndexStore.publish_staged)
        )
        with pytest.raises(RuntimeError):
            sync(repo, db)
    staged_before, _ = _staged(db)
    assert len(staged_before) == 3

    # History moves on before the retry: one staged file is dropped, one is
    # MOVED (same blob, new path — its staged chunks carry the old path and
    # must not be reused), one stays.
    (repo / "pyserver" / "moved").mkdir()
    from tests.support.issue8 import git

    git(repo, "mv", "pyserver/stage_b_two.py", "pyserver/moved/stage_b_two.py")
    commit_files(repo, {"pyserver/stage_b_one.py": None}, "drop one, move one")

    stats = sync(repo, db)
    assert stats.blobs_indexed == 2
    assert _staged(db) == ({}, [])

    rebuild = tmp / "rebuild.db"
    sync(repo, rebuild)
    assert golden(db) == golden(rebuild)
    store = SQLiteIndexStore(db)
    try:
        paths = {
            row[0]
            for row in store.conn.execute(
                "SELECT DISTINCT c.file_path FROM chunks c "
                "JOIN blobs b ON b.blob_hash = c.blob_hash AND b.active = 1"
            )
        }
    finally:
        store.close()
    assert "pyserver/moved/stage_b_two.py" in paths
    assert "pyserver/stage_b_two.py" not in paths
    assert "pyserver/stage_b_one.py" not in paths
