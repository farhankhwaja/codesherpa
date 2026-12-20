"""Issue #8: publication is atomic, a crash at any point converges to a
clean rebuild on retry, one git revision is pinned for the whole sync, and
the published generation identity survives crashes (F04).

The fault points are chosen so the first four tests are meaningful against
the pre-#8 implementation too (they are the failing-first reproductions of
defects D1-D4 and D9 in the plan).
"""

from __future__ import annotations

import json
import signal
import sys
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
    meta,
    py_module,
    sync_killed_at,
)


# the package re-exports the `sync` FUNCTION under the same name as the module
sync_module = sys.modules["codesherpa.gitlayer.sync"]


@pytest.fixture()
def env(miniproject: Path, tmp_path: Path):
    repo = clone_fixture(miniproject, tmp_path / "repo")
    db = tmp_path / "index.db"
    sync(repo, db)
    return repo, db, tmp_path


def _change(repo: Path, tag: str = "x") -> str:
    """A commit that adds, modifies (via a new caller) and removes files."""
    return commit_files(
        repo,
        {
            f"pyserver/atom_{tag}_a.py": py_module(f"atom_{tag}_a"),
            f"pyserver/atom_{tag}_b.py": py_module(f"atom_{tag}_b", "beta"),
            f"pyserver/atom_{tag}_c.py": (
                f"from pyserver.atom_{tag}_a import atom_{tag}_a_entry\n\n\n"
                f"def atom_{tag}_c_run() -> int:\n"
                f"    return atom_{tag}_a_entry(3)\n"
            ),
        },
        f"atomicity change {tag}",
    )


def _rebuild(repo: Path, tmp: Path, name: str = "rebuild.db") -> dict:
    target = tmp / name
    sync(repo, target)
    return golden(target)


def _patch_first_existing(monkeypatch, names: str, nth: int = 1) -> None:
    """Fail once in whichever of ``a|b`` exists (pre- and post-#8 names)."""
    for name in names.split("|"):
        if hasattr(SQLiteIndexStore, name):
            monkeypatch.setattr(
                SQLiteIndexStore, name, FailOnce(getattr(SQLiteIndexStore, name), nth=nth)
            )


def _assert_no_chunkless_active_blobs(db: Path) -> None:
    store = SQLiteIndexStore(db)
    try:
        rows = store.conn.execute(
            """
            SELECT b.blob_hash FROM blobs b
            WHERE b.active = 1 AND b.size_bytes > 0
              AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.blob_hash = b.blob_hash)
            """
        ).fetchall()
    finally:
        store.close()
    assert rows == []


# ------------------------------------------------- fault injection (D1-D4)


def test_failure_while_writing_a_new_blob_converges_on_retry(env, monkeypatch) -> None:
    """D1: a fault between a blob's row and its chunks must not leave a
    known-but-chunkless blob that every later sync skips forever."""
    repo, db, tmp = env
    _change(repo)
    with monkeypatch.context() as patch:
        _patch_first_existing(patch, "add_chunks|stage_blob", nth=2)
        with pytest.raises(RuntimeError, match="injected fault"):
            sync(repo, db)
    sync(repo, db)  # retry
    _assert_no_chunkless_active_blobs(db)
    assert golden(db) == _rebuild(repo, tmp)


def test_graph_failure_keeps_the_previous_publication_whole(env, monkeypatch) -> None:
    """D2-D4: if the graph cannot be written, readers must still see the
    previous files, blobs, chunks, symbols, edges AND head — together."""
    repo, db, tmp = env
    state_a, head_a = golden(db), meta(db, "last_sync_head")
    assert state_a["symbols"] and state_a["edges"]

    _change(repo)
    with monkeypatch.context() as patch:
        patch.setattr(SQLiteIndexStore, "add_edges", FailOnce(SQLiteIndexStore.add_edges))
        with pytest.raises(RuntimeError, match="injected fault"):
            sync(repo, db)

    assert golden(db) == state_a  # not new files with an old/empty graph
    assert meta(db, "last_sync_head") == head_a

    sync(repo, db)
    assert golden(db) == _rebuild(repo, tmp)
    assert meta(db, "last_sync_head") == head(repo)


@pytest.mark.parametrize(
    "fault,nth",
    [
        ("add_chunks|stage_blob", 2),  # while staging new blobs
        ("map_files", 1),  # at/inside publication
        ("add_edges", 1),  # late inside publication
    ],
)
def test_sigkill_leaves_previous_publication_and_retry_converges(env, fault, nth) -> None:
    repo, db, tmp = env
    state_a, head_a = golden(db), meta(db, "last_sync_head")
    _change(repo)

    assert sync_killed_at(repo, db, fault, nth) == -signal.SIGKILL

    assert golden(db) == state_a
    assert meta(db, "last_sync_head") == head_a

    sync(repo, db)  # a dead writer's lock must not block this
    _assert_no_chunkless_active_blobs(db)
    assert golden(db) == _rebuild(repo, tmp)


# ----------------------------------------------------- revision pinning (D9)


def test_one_revision_is_pinned_for_tree_and_metadata(env, monkeypatch) -> None:
    """A commit that lands while the sync runs must not produce metadata
    naming one commit over the content of another."""
    repo, db, _tmp = env
    head_before = head(repo)
    real_load = sync_module.IgnoreRules.load
    landed: list[str] = []

    def load_and_commit(root):
        if not landed:  # runs under the sync lock, once
            landed.append(
                commit_files(repo, {"pyserver/late_arrival.py": py_module("late_arrival")}, "late")
            )
        return real_load(root)

    monkeypatch.setattr(sync_module.IgnoreRules, "load", staticmethod(load_and_commit))
    stats = sync(repo, db)

    store = SQLiteIndexStore(db)
    try:
        files = store.files_for_ref("HEAD")
        recorded = store.get_meta("last_sync_head")
    finally:
        store.close()
    indexed_late = "pyserver/late_arrival.py" in files
    assert recorded in (head_before, landed[0])
    assert indexed_late == (recorded == landed[0]), (
        f"metadata names {recorded[:8]} but late file indexed={indexed_late}"
    )
    # honest freshness reporting (O8): the sync says HEAD has moved on
    assert stats.head == recorded
    assert stats.current_head == landed[0]
    assert stats.head_moved == (recorded != landed[0])


def test_sync_reports_no_head_movement_normally(env) -> None:
    repo, db, _tmp = env
    stats = sync(repo, db)
    assert stats.head == stats.current_head == head(repo)
    assert stats.head_moved is False


# ------------------------------------------------ generation identity (F04)


def _record(db: Path) -> dict:
    return json.loads(meta(db, "publication_record"))


def test_generation_advances_only_when_the_published_view_changes(env) -> None:
    repo, db, _tmp = env
    first = generation(db)
    assert first == 1
    assert sync(repo, db).generation_advanced is False
    assert generation(db) == first  # a no-op sync is not a new generation

    _change(repo)
    stats = sync(repo, db)
    assert stats.generation_advanced is True
    assert generation(db) == stats.generation == first + 1
    assert _record(db)["head"] == head(repo)


def test_publication_record_describes_the_stored_graph(env) -> None:
    _repo, db, _tmp = env
    record = _record(db)
    store = SQLiteIndexStore(db)
    try:
        assert record["graph_digest"] == store.stored_graph_digest()
        assert record["generation"] == store.generation()
        assert record["head"] == store.get_meta("last_sync_head")
    finally:
        store.close()


def test_crash_after_cache_invalidation_still_advances_generation(env, monkeypatch) -> None:
    """F04: extractor upgraded on an unchanged HEAD. The facts cache is
    invalidated (and its tag committed) before publication; a crash there
    must not make the retry look like a no-op."""
    from codesherpa.graph import index as graph_index

    repo, db, _tmp = env
    before = generation(db)
    monkeypatch.setattr(graph_index, "extraction_tag", lambda: "extractor-v-next")
    monkeypatch.setattr(sync_module, "extraction_tag", lambda: "extractor-v-next")

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteIndexStore, "map_files", FailOnce(SQLiteIndexStore.map_files))
        with pytest.raises(RuntimeError, match="injected fault"):
            sync(repo, db)
    # the CACHE tag already moved, the published identity did not
    assert meta(db, "graph_facts_tag") == "extractor-v-next"
    assert _record(db)["graph_tag"] != "extractor-v-next"
    assert generation(db) == before

    stats = sync(repo, db)  # retry: same HEAD, same files, same activation
    assert stats.generation_advanced is True
    assert generation(db) == before + 1
    assert _record(db)["graph_tag"] == "extractor-v-next"

    assert sync(repo, db).generation_advanced is False  # and then it settles


def test_crash_just_before_publication_bumps_exactly_once_on_retry(env, monkeypatch) -> None:
    repo, db, _tmp = env
    before = generation(db)
    _change(repo)
    with monkeypatch.context() as patch:
        patch.setattr(
            SQLiteIndexStore, "publish_staged", FailOnce(SQLiteIndexStore.publish_staged)
        )
        with pytest.raises(RuntimeError):
            sync(repo, db)
    assert generation(db) == before
    sync(repo, db)
    assert generation(db) == before + 1
    sync(repo, db)
    assert generation(db) == before + 1


def test_publication_is_a_single_transaction(env, monkeypatch) -> None:
    """Every publishing write happens inside one open transaction."""
    repo, db, _tmp = env
    _change(repo)
    seen: dict[str, bool] = {}

    def spy(name):
        real = getattr(SQLiteIndexStore, name)

        def wrapper(self, *args, **kwargs):
            seen[name] = self.in_transaction and self.conn.in_transaction
            return real(self, *args, **kwargs)

        return wrapper

    for name in ("publish_staged", "set_blobs_active", "map_files", "replace_graph",
                 "write_publication"):
        monkeypatch.setattr(SQLiteIndexStore, name, spy(name))
    sync(repo, db)
    assert seen == {
        "publish_staged": True,
        "set_blobs_active": True,
        "map_files": True,
        "replace_graph": True,
        "write_publication": True,
    }
