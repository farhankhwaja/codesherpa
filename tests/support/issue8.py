"""Shared helpers for the issue #8 regression tests (atomic publication,
reader snapshots, lock lifecycle, embedding handoff, migration).

Everything here is test-only. In particular :func:`legacy_sync` replays the
*pre-#8* publication sequence — the same store calls in the same order, each
committed separately — so the migration tests can exercise downgrade,
legacy crash windows and re-upgrade without shipping old code.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Issue8 Bot",
    "GIT_AUTHOR_EMAIL": "issue8@example.com",
    "GIT_COMMITTER_NAME": "Issue8 Bot",
    "GIT_COMMITTER_EMAIL": "issue8@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        env={**os.environ, **GIT_ENV},
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def clone_fixture(miniproject: Path, dest: Path) -> Path:
    shutil.copytree(miniproject, dest)
    shutil.rmtree(dest / ".sherpa", ignore_errors=True)
    return dest


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def commit_files(repo: Path, files: dict[str, Optional[str]], message: str) -> str:
    """Write (or delete, value None) ``files`` and commit; returns new HEAD."""
    for rel, text in files.items():
        target = repo / rel
        if text is None:
            git(repo, "rm", "-q", rel)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        git(repo, "add", rel)
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return head(repo)


def py_module(name: str, body_word: str = "alpha") -> str:
    """A small python module with distinctive, searchable identifiers."""
    return (
        f'"""Module {name}: {body_word} retry handling for http requests."""\n\n\n'
        f"def {name}_entry(value: int) -> int:\n"
        f'    """Entry point of {name} ({body_word})."""\n'
        f"    return {name}_helper(value) + 1\n\n\n"
        f"def {name}_helper(value: int) -> int:\n"
        f'    """Helper used by {name}_entry; {body_word} retry backoff."""\n'
        f"    return value * 2\n"
    )


def copy_db(src: Path, dest: Path) -> Path:
    """Copy an index database including its WAL sidecars."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(src) + suffix)
        if candidate.exists():
            shutil.copy(candidate, Path(str(dest) + suffix))
    return dest


def golden(db: Path) -> dict:
    from tests.test_golden import golden_state

    return golden_state(db)


def meta(db: Path, key: str) -> Optional[str]:
    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def generation(db: Path) -> int:
    value = meta(db, "index_generation")
    return int(value) if value is not None else 0


QUERIES = [
    "retry logic for http requests",
    "retry backoff helper",
    "validate title",
    "entry point alpha",
    "token session auth",
]


def bm25(db: Path, limit: int = 1000) -> list[dict[str, float]]:
    """Per query: {chunk_id: bm25 score} over the PUBLISHED view."""
    from codesherpa.store.sqlite_store import SQLiteIndexStore

    store = SQLiteIndexStore(db)
    try:
        return [dict(store.fts_search(query, limit=limit)) for query in QUERIES]
    finally:
        store.close()


def bm25_ranked(db: Path, limit: int = 50) -> list[list[tuple[str, float]]]:
    """Per query: the ranked (chunk_id, score) list, order included."""
    from codesherpa.store.sqlite_store import SQLiteIndexStore

    store = SQLiteIndexStore(db)
    try:
        return [store.fts_search(query, limit=limit) for query in QUERIES]
    finally:
        store.close()


def FailOnce(real, nth: int = 1, exc: Optional[BaseException] = None):
    """Patch helper: a function that raises on its Nth call, then behaves.

    Returns a plain function (so it binds as a method when set on a class).
    """
    state = {"calls": 0, "fired": False}
    error = exc or RuntimeError("injected fault")

    def patched(*args, **kwargs):
        state["calls"] += 1
        if not state["fired"] and state["calls"] >= nth:
            state["fired"] = True
            raise error
        return real(*args, **kwargs)

    patched.state = state  # type: ignore[attr-defined]
    return patched


# --------------------------------------------------------------- legacy sync

LEGACY_STEPS = (
    "blob",  # after the first add_blob, before its add_chunks  (defect D1)
    "activation",  # after set_blobs_active, before map_files
    "files",  # after map_files, before the graph DELETE
    "graph_delete",  # after DELETE symbols/edges, before add_symbols
    "symbols",  # after add_symbols, before add_edges
    "edges",  # after add_edges, before the sync metadata
)


class LegacyCrash(Exception):
    pass


def legacy_sync(repo: Path, db: Path, crash_after: Optional[str] = None) -> None:
    """Replay the pre-#8 sync: same writes, same order, one commit each.

    ``crash_after`` stops (as a crashed process would) right after the named
    step of :data:`LEGACY_STEPS`, leaving exactly the partial state the old
    implementation could leave behind.
    """
    from codesherpa.chunker import chunk_blob, detect_language
    from codesherpa.gitlayer.ignore import IgnoreRules, looks_binary
    from codesherpa.gitlayer.repo import (
        blob_size,
        head_commit_hex,
        head_tree_blobs,
        open_repo,
        read_blob,
        repo_root,
    )
    from codesherpa.graph.extract import SourceFile, extract_project
    from codesherpa.graph.languages import language_for_path
    from codesherpa.store.sqlite_store import SQLiteIndexStore

    assert crash_after is None or crash_after in LEGACY_STEPS

    def crash(step: str) -> None:
        if crash_after == step:
            raise LegacyCrash(step)

    pyrepo = open_repo(repo)
    root = repo_root(pyrepo)
    head_hex = head_commit_hex(pyrepo)
    store = SQLiteIndexStore(db)
    try:
        ignore = IgnoreRules.load(root)
        candidates = {
            path: blob
            for path, blob in head_tree_blobs(pyrepo).items()
            if not ignore.skip_path(path, blob_size(pyrepo, blob))
        }
        blob_to_path: dict[str, str] = {}
        for path in sorted(candidates):
            blob_to_path.setdefault(candidates[path], path)
        already_active = store.active_blobs()
        binary: set[str] = set()
        for blob_hash, path in sorted(blob_to_path.items()):
            if store.has_blob(blob_hash):
                continue
            data = read_blob(pyrepo, blob_hash)
            if looks_binary(data):
                binary.add(blob_hash)
                continue
            language = detect_language(path)
            chunks = chunk_blob(blob_hash, data, path, language)
            store.add_blob(blob_hash, language, len(data))
            crash("blob")
            store.add_chunks(chunks)
        desired = {b for b in blob_to_path if b not in binary}
        file_map = {p: b for p, b in candidates.items() if b not in binary}
        store.set_blobs_active(already_active - desired, active=False)
        store.set_blobs_active(desired - already_active, active=True)
        crash("activation")
        store.map_files("HEAD", file_map)
        crash("files")
        sources = [
            SourceFile(
                path=path,
                blob_hash=file_map[path],
                language=language_for_path(path),
                data=read_blob(pyrepo, file_map[path]),
            )
            for path in sorted(file_map)
            if language_for_path(path) is not None
        ]
        symbols, edges = extract_project(sources)
        with store.transaction():
            store.conn.execute("DELETE FROM symbols")
            store.conn.execute("DELETE FROM edges")
        crash("graph_delete")
        store.add_symbols(symbols)
        crash("symbols")
        store.add_edges(edges)
        crash("edges")
        store.set_meta("last_sync", datetime.now(timezone.utc).isoformat())
        store.set_meta("last_sync_head", head_hex or "")
    except LegacyCrash:
        pass
    finally:
        store.close()


# ------------------------------------------------------ subprocess entrypoints


def lock_worker(path_str: str, sentinel_str: str, rounds: int, results) -> None:
    """Mutual-exclusion worker: the critical section is verified
    independently of the lock, by exclusive-creating a sentinel."""
    from codesherpa.gitlayer.lock import FileLock

    violations = 0
    try:
        for _ in range(rounds):
            with FileLock(Path(path_str), timeout=60):
                try:
                    fd = os.open(sentinel_str, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except FileExistsError:
                    violations += 1
                    continue
                os.close(fd)
                time.sleep(0.002)
                os.unlink(sentinel_str)
        results.put(("ok", violations))
    except Exception as exc:  # pragma: no cover - failure reporting
        results.put((f"error: {exc!r}", violations))


_HOLDER_SCRIPT = """
import sys, time
from pathlib import Path
from codesherpa.gitlayer.lock import FileLock
lock = FileLock(Path(sys.argv[1]), timeout=10)
lock.acquire()
print("held", flush=True)
time.sleep(600)
"""


def spawn_lock_holder(path: Path) -> subprocess.Popen:
    """A child process that holds ``path`` until killed."""
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER_SCRIPT, str(path)],
        stdout=subprocess.PIPE,
        text=True,
        cwd=Path(__file__).resolve().parents[2],
    )
    assert proc.stdout is not None
    line = proc.stdout.readline().strip()
    assert line == "held", line
    return proc


_KILL_SCRIPT = """
import os, signal, sys
from codesherpa.gitlayer.sync import sync
from codesherpa.store.sqlite_store import SQLiteIndexStore

repo, db, fault, nth = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
targets = [name for name in fault.split("|") if hasattr(SQLiteIndexStore, name)]
assert targets, fault
state = {"calls": 0}

def make(real):
    def patched(self, *args, **kwargs):
        state["calls"] += 1
        if state["calls"] >= nth:
            os.kill(os.getpid(), signal.SIGKILL)
        return real(self, *args, **kwargs)
    return patched

for name in targets:
    setattr(SQLiteIndexStore, name, make(getattr(SQLiteIndexStore, name)))
sync(repo, db)
print("completed-without-fault", flush=True)
"""


def sync_killed_at(repo: Path, db: Path, fault: str, nth: int = 1) -> int:
    """Run ``sync`` in a child that SIGKILLs itself on the ``nth`` call of
    the store method(s) named by ``fault`` (``a|b`` = whichever exists)."""
    proc = subprocess.run(
        [sys.executable, "-c", _KILL_SCRIPT, str(repo), str(db), fault, str(nth)],
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parents[2],
        timeout=120,
    )
    assert "completed-without-fault" not in proc.stdout, "fault point never reached"
    return proc.returncode
