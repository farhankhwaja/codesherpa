"""Issue #8 (F07): transaction and snapshot semantics of the SQLite store."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from codesherpa.store.sqlite_store import SQLiteIndexStore


@pytest.fixture()
def store(tmp_path: Path) -> SQLiteIndexStore:
    s = SQLiteIndexStore(tmp_path / "index.db")
    yield s
    s.close()


def _meta_via_other_connection(store: SQLiteIndexStore, key: str):
    conn = sqlite3.connect(store.db_path)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def test_mutators_called_alone_commit_themselves(store: SQLiteIndexStore) -> None:
    store.set_meta("alone", "1")
    assert not store.conn.in_transaction
    assert _meta_via_other_connection(store, "alone") == "1"


def test_outer_transaction_commits_everything_at_once(store: SQLiteIndexStore) -> None:
    with store.transaction():
        store.set_meta("a", "1")
        store.add_blob("b" * 40, "python", 10)
        assert _meta_via_other_connection(store, "a") is None  # not yet visible
    assert _meta_via_other_connection(store, "a") == "1"
    assert store.has_blob("b" * 40)


def test_outer_exception_rolls_everything_back(store: SQLiteIndexStore) -> None:
    with pytest.raises(ValueError):
        with store.transaction():
            store.set_meta("a", "1")
            store.add_blob("b" * 40, "python", 10)
            raise ValueError("boom")
    assert store.get_meta("a") is None
    assert not store.has_blob("b" * 40)
    assert not store.in_transaction and not store.conn.in_transaction
    store.set_meta("after", "ok")  # the store is still usable
    assert store.get_meta("after") == "ok"


def test_inner_failure_caught_by_caller_cannot_commit_partial_inner_work(
    store: SQLiteIndexStore,
) -> None:
    with store.transaction():
        store.set_meta("outer", "kept")
        try:
            with store.transaction():
                store.set_meta("inner_1", "lost")
                store.add_blob("c" * 40, "python", 5)
                raise KeyError("inner fault")
        except KeyError:
            pass  # the outer caller swallows it and carries on
        store.set_meta("outer_2", "kept")
    assert store.get_meta("outer") == "kept"
    assert store.get_meta("outer_2") == "kept"
    assert store.get_meta("inner_1") is None
    assert not store.has_blob("c" * 40)


def test_nested_success_is_part_of_the_outer_transaction(store: SQLiteIndexStore) -> None:
    with pytest.raises(RuntimeError):
        with store.transaction():
            with store.transaction():
                store.set_meta("inner", "1")
            raise RuntimeError("outer fault after a successful inner block")
    assert store.get_meta("inner") is None


class _FailingCommit:
    """Connection proxy whose next COMMIT fails (disk full, I/O error...)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.armed = True

    def execute(self, sql, *args):
        if self.armed and sql.strip().upper() == "COMMIT":
            self.armed = False
            raise sqlite3.OperationalError("disk I/O error (injected)")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_commit_failure_rolls_back_and_leaves_the_store_usable(store: SQLiteIndexStore) -> None:
    real = store.conn
    store.conn = _FailingCommit(real)
    with pytest.raises(sqlite3.OperationalError, match="injected"):
        with store.transaction():
            store.set_meta("doomed", "1")
    store.conn = real
    assert not store.in_transaction and not real.in_transaction
    assert store.get_meta("doomed") is None
    with store.transaction():  # retry succeeds
        store.set_meta("doomed", "2")
    assert _meta_via_other_connection(store, "doomed") == "2"


# ------------------------------------------------------------ read snapshots


def test_snapshot_does_not_see_later_commits_until_it_ends(store: SQLiteIndexStore) -> None:
    store.set_meta("k", "old")
    writer = SQLiteIndexStore(store.db_path)
    try:
        with store.read_snapshot():
            assert store.get_meta("k") == "old"
            writer.set_meta("k", "new")
            assert store.get_meta("k") == "old"  # still the pinned publication
        assert store.get_meta("k") == "new"
    finally:
        writer.close()


def test_snapshot_is_pinned_before_the_first_read(store: SQLiteIndexStore) -> None:
    """A deferred BEGIN alone pins nothing; the snapshot must be taken at
    entry, not at whatever statement happens to run first."""
    store.set_meta("k", "old")
    writer = SQLiteIndexStore(store.db_path)
    try:
        with store.read_snapshot():
            writer.set_meta("k", "new")  # commits before our first own read
            assert store.get_meta("k") == "old"
    finally:
        writer.close()


def test_nested_snapshot_is_a_passthrough(store: SQLiteIndexStore) -> None:
    store.set_meta("k", "old")
    writer = SQLiteIndexStore(store.db_path)
    try:
        with store.read_snapshot():
            with store.read_snapshot():
                writer.set_meta("k", "new")
                assert store.get_meta("k") == "old"
            # leaving the INNER snapshot must not end the outer one
            assert store.get_meta("k") == "old"
        assert store.get_meta("k") == "new"
    finally:
        writer.close()


def test_snapshot_inside_a_write_transaction_is_a_passthrough(store: SQLiteIndexStore) -> None:
    with store.transaction():
        store.set_meta("k", "v")
        with store.read_snapshot():
            assert store.get_meta("k") == "v"
        assert store.in_transaction  # the snapshot did not end the transaction
    assert store.get_meta("k") == "v"


def test_write_inside_a_snapshot_is_refused_up_front(store: SQLiteIndexStore) -> None:
    with store.read_snapshot():
        with pytest.raises(RuntimeError, match="read snapshot"):
            store.set_meta("k", "v")
    store.set_meta("k", "v")  # fine once the snapshot is closed
    assert store.get_meta("k") == "v"


def test_snapshot_released_when_the_body_raises(store: SQLiteIndexStore) -> None:
    with pytest.raises(ZeroDivisionError):
        with store.read_snapshot():
            1 / 0
    assert not store.conn.in_transaction
    store.set_meta("k", "v")


def test_failed_snapshot_cleanup_leaves_a_usable_connection(store: SQLiteIndexStore) -> None:
    store.set_meta("k", "v")
    with store.read_snapshot():
        # sabotage: end the transaction behind the store's back, so its own
        # ROLLBACK on exit fails
        store.conn.execute("ROLLBACK")
    assert not store.conn.in_transaction
    assert store.get_meta("k") == "v"
    store.set_meta("k", "w")
    with store.read_snapshot():
        assert store.get_meta("k") == "w"


# ------------------------------------------------- read-only open (F07/D11)


def test_opening_an_existing_database_does_not_write(store: SQLiteIndexStore) -> None:
    """A reader must be able to connect while a publication is in flight."""
    blocker = sqlite3.connect(store.db_path, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")  # a sync holding the write lock
    try:
        blocker.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('x', 'y')")
        started = time.monotonic()
        reader = SQLiteIndexStore(store.db_path)
        try:
            assert time.monotonic() - started < 2.0, "open waited on the write lock"
            assert reader.get_meta("schema_version") == "1"
            assert reader.get_meta("x") is None  # uncommitted, invisible
        finally:
            reader.close()
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()


def test_missing_objects_are_added_on_open(tmp_path: Path) -> None:
    """Upgrade path: a pre-#8 database lacks the staging tables."""
    db = tmp_path / "old.db"
    first = SQLiteIndexStore(db)
    first.set_meta("kept", "yes")
    first.conn.execute("DROP TABLE staged_chunks")
    first.conn.execute("DROP TABLE staged_blobs")
    first.close()

    reopened = SQLiteIndexStore(db)
    try:
        assert reopened.staged_blobs() == {}
        assert reopened.get_meta("kept") == "yes"
        assert reopened.get_meta("schema_version") == "1"
    finally:
        reopened.close()
