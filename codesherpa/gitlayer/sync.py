"""Incremental sync: diff the HEAD tree against indexed blobs (CLAUDE.md §7.1).

The core loop of the whole product. Blobs are content-addressed, so only
genuinely new blobs are read/chunked; blobs no longer reachable from the
indexed ref are soft-deactivated (never deleted — switching back is free).

A from-scratch rebuild is just ``sync`` into a fresh database file; the
Golden Test holds the two paths to identical active state.

Transaction and snapshot boundaries (issue #8, DECISIONS D53)
-------------------------------------------------------------
Everything below runs under the sync lock, against ONE commit resolved after
the lock was acquired (``resolve_head``) — the tree walked, the blobs read
and the recorded ``last_sync_head`` are the same revision by construction.

1. **Reconcile** staging rows left by an earlier, interrupted sync.
2. **Stage** — each blob that needs indexing is parsed outside any
   transaction, then written to ``staged_blobs``/``staged_chunks`` in one
   short transaction. Readers never query those tables: nothing about the
   published index (result sets, BM25 statistics, counts) changes here.
   Pass-1 graph facts go to the writer-only ``graph_facts`` cache.
3. **Compute** — cross-file graph resolution and its digest, in memory.
4. **Publish** — ONE ``BEGIN IMMEDIATE`` transaction moves the staged rows
   into ``blobs``/``chunks``/``chunks_fts``, applies activation, replaces the
   file mapping and the graph, and writes the sync metadata, the generation
   and the publication record. COMMIT is the publication point; any failure
   rolls all of it back and leaves the previous publication intact.

A crash before step 4 leaves only staging/cache rows; a crash inside step 4
is rolled back by SQLite. Either way the next sync converges to exactly what
a clean rebuild produces.
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from codesherpa.chunker import chunk_blob, detect_language
from codesherpa.gitlayer.ignore import IgnoreRules, looks_binary
from codesherpa.gitlayer.lock import FileLock
from codesherpa.gitlayer.repo import (
    blob_size,
    head_commit_hex,
    open_repo,
    read_blob,
    repo_root,
    resolve_head,
    tree_blobs,
)
from codesherpa.graph.extract import extraction_tag
from codesherpa.graph.index import prepare_graph, write_graph
from codesherpa.store.sqlite_store import (
    SQLiteIndexStore,
    canonical_graph_rows,
    graph_digest,
)

# The single ref Phase 1 tracks: whatever HEAD points at right now. Hooks
# fire on every history-changing operation, so the index follows checkouts.
INDEXED_REF = "HEAD"


@dataclass
class SyncStats:
    head: str | None = None
    blobs_indexed: int = 0
    blobs_reactivated: int = 0
    blobs_deactivated: int = 0
    chunks_added: int = 0
    files_mapped: int = 0
    symbols_indexed: int = 0
    edges_indexed: int = 0
    paths_skipped: int = 0
    binary_blobs_skipped: int = 0
    lines_indexed: int = 0
    seconds: float = 0.0
    warnings: list[str] = field(default_factory=list)
    # -- issue #8: publication identity and honest freshness reporting
    blobs_repaired: int = 0
    """Chunkless legacy blobs re-indexed and published by this sync."""
    generation: int = 0
    """Published generation after this sync."""
    generation_advanced: bool = False
    """True when this sync changed the published view."""
    current_head: str | None = None
    """HEAD as re-read after publishing (reporting only; ``head`` is what
    was actually indexed)."""
    publish_seconds: float = 0.0
    """Wall time inside the single publish transaction."""
    graph_verify_seconds: float = 0.0
    """Wall time hashing the stored graph for the foreign-write check."""

    legacy_lock_recovered: bool = False
    """A pre-#8 lock file was taken over at the operator's explicit request."""

    @property
    def head_moved(self) -> bool:
        """HEAD changed while this sync ran: the index is one sync behind."""
        return self.current_head != self.head


SYNC_LOCK_TIMEOUT = 30.0
"""Seconds a sync waits for the index lock before giving up."""


def default_db_path(root: Path) -> Path:
    return root / ".sherpa" / "index.db"


def sync(
    repo_path: Path | str,
    db_path: Path | str | None = None,
    quiet: bool = True,
    recover_legacy_lock: bool = False,
) -> SyncStats:
    """Bring the index at ``db_path`` up to date with the repo's HEAD.

    ``recover_legacy_lock`` is the operator's explicit assertion that no
    pre-upgrade sherpa is writing this index; it lets the sync take over a
    pre-#8 lock file whose recorded PID is alive (ambiguous ownership —
    see ``gitlayer/lock.py``). It never overrides a kernel-held lock.
    """
    started = time.perf_counter()
    repo = open_repo(Path(repo_path))
    root = repo_root(repo)
    db = Path(db_path) if db_path is not None else default_db_path(root)
    db.parent.mkdir(parents=True, exist_ok=True)

    stats = SyncStats()
    lock = FileLock(
        db.with_name(db.name + ".lock"),
        timeout=SYNC_LOCK_TIMEOUT,
        recover_legacy=recover_legacy_lock,
    )
    with lock:
        stats.legacy_lock_recovered = lock.recovered_legacy_pid is not None
        store = SQLiteIndexStore(db)
        try:
            _sync_locked(repo, root, store, stats, quiet=quiet, lock=lock)
        finally:
            store.close()
    # Reporting only — never fed back into what was indexed. If HEAD moved
    # while we ran, say so instead of presenting the index as current.
    try:
        stats.current_head = head_commit_hex(open_repo(root))
    except Exception:
        stats.current_head = stats.head
    stats.seconds = time.perf_counter() - started

    if stats.legacy_lock_recovered and not quiet:
        print(
            "sherpa sync: took over a lock file left by a pre-upgrade sherpa "
            "(as requested with --recover-legacy-lock)",
            file=sys.stderr,
        )
    if not quiet:
        print(
            f"sherpa sync: {stats.blobs_indexed} new blobs, "
            f"{stats.blobs_reactivated} reactivated, "
            f"{stats.blobs_deactivated} deactivated, "
            f"{stats.files_mapped} files @ {stats.head or 'unborn HEAD'} "
            f"({stats.seconds:.2f}s)",
            file=sys.stderr,
        )
        if stats.head_moved:
            print(
                f"sherpa sync: HEAD moved while syncing — indexed "
                f"{stats.head or 'unborn HEAD'}, HEAD is now "
                f"{stats.current_head or 'unborn HEAD'}; run `sherpa sync` again",
                file=sys.stderr,
            )
        for warning in stats.warnings:
            print(f"sherpa sync: warning: {warning}", file=sys.stderr)
    return stats


def _line_count(data: bytes) -> int:
    return data.count(b"\n") + (0 if data.endswith(b"\n") or not data else 1)


def _sync_locked(
    repo,
    root: Path,
    store: SQLiteIndexStore,
    stats: SyncStats,
    quiet: bool = True,
    lock: FileLock | None = None,
) -> None:
    # ---- pin ONE revision for the whole sync (tree, blob reads, metadata)
    head_hex, tree = resolve_head(repo)
    stats.head = head_hex
    recorded_head = head_hex or ""

    ignore = IgnoreRules.load(root)
    candidates: dict[str, str] = {}  # path -> blob
    for path, blob_hash in tree_blobs(repo, tree).items():
        if ignore.skip_path(path, blob_size(repo, blob_hash)):
            stats.paths_skipped += 1
        else:
            candidates[path] = blob_hash

    # One blob may live at several paths; index it once under the first path
    # in sorted order so incremental and rebuild agree deterministically.
    blob_to_path: dict[str, str] = {}
    for path in sorted(candidates):
        blob_to_path.setdefault(candidates[path], path)

    known = store.known_blobs()
    already_active = store.active_blobs()
    # Legacy repair (pre-#8 partial write): a known non-empty blob with no
    # chunks is re-indexed and its chunks are PUBLISHED with everything else
    # below — nothing is deleted first. Detected on every sync, so damage
    # reintroduced by a downgraded binary heals on the next sync after
    # re-upgrade.
    damaged = store.chunkless_blobs(b for b in blob_to_path if b in known)
    need = [b for b in sorted(blob_to_path) if b not in known or b in damaged]
    need_set = set(need)

    # ---- 1. reconcile staging rows left by an interrupted sync
    staged = store.staged_blobs()
    reusable: set[str] = set()
    for blob_hash, (language, _size, path) in staged.items():
        if (
            blob_hash in need_set
            and path == blob_to_path[blob_hash]
            and language == detect_language(path)
        ):
            reusable.add(blob_hash)
    store.discard_staged(b for b in staged if b not in reusable)

    # ---- 2. stage: parse outside any transaction, one short txn per blob
    binary_blobs: set[str] = set()
    to_publish: list[str] = []
    step = max(1, len(need) // 10)
    for done, blob_hash in enumerate(need, start=1):
        path = blob_to_path[blob_hash]
        # per-file progress so a long first index is distinguishable from a
        # hang (Phase 6 hardening finding, D38)
        if not quiet and len(need) > 20 and (done % step == 0 or done == len(need)):
            print(f"sherpa sync: indexing files {done}/{len(need)}", file=sys.stderr, flush=True)
        data = read_blob(repo, blob_hash)
        if looks_binary(data):
            binary_blobs.add(blob_hash)
            stats.binary_blobs_skipped += 1
            continue
        if blob_hash not in reusable:
            language = detect_language(path)
            chunks = chunk_blob(blob_hash, data, path, language)
            store.stage_blob(blob_hash, language, len(data), path, chunks)
            if lock is not None:
                lock.touch()
        to_publish.append(blob_hash)
        if blob_hash in damaged:
            stats.blobs_repaired += 1
        else:
            stats.blobs_indexed += 1
        stats.lines_indexed += _line_count(data)

    # Binary blobs are never stored, so drop them from this sync's world view
    # (they get re-sniffed next sync; cheap, and keeps the store pure).
    desired_active = {b for b in blob_to_path if b not in binary_blobs}
    file_map = {p: b for p, b in candidates.items() if b not in binary_blobs}

    to_deactivate = already_active - desired_active
    to_reactivate = desired_active - already_active
    stats.blobs_deactivated = len(to_deactivate)
    stats.blobs_reactivated = len(to_reactivate & known)
    stats.files_mapped = len(file_map)

    # ---- 3. compute the graph in memory (no transaction, nothing published)
    # Symbols/edges are a pure function of the active mapping and are
    # recomputed + replaced every sync (DECISIONS D19). The per-blob
    # extraction cache (D48) means this parses only blobs whose facts are not
    # cached yet, so the reader is passed lazily.
    symbols, edges = prepare_graph(store, file_map, lambda blob: read_blob(repo, blob))
    stats.symbols_indexed, stats.edges_indexed = len(symbols), len(edges)
    new_digest = graph_digest(*canonical_graph_rows(symbols, edges))
    graph_tag = extraction_tag()
    if lock is not None:
        lock.touch()

    # ---- did the published view change? (generation identity, F04/R01)
    record = store.publication_record()
    verify_started = time.perf_counter()
    stored_digest = store.stored_graph_digest()
    stats.graph_verify_seconds = time.perf_counter() - verify_started
    # Foreign write: the record is missing, or it no longer describes what is
    # stored — i.e. something other than this protocol (a pre-#8 binary)
    # published since. Decided from the STORED graph's digest, not from row
    # counts and not from the graph_facts cache tag.
    foreign_write = (
        record is None
        or record.get("head") != (store.get_meta("last_sync_head") or "")
        or record.get("graph_digest") != stored_digest
    )
    changed = (
        foreign_write
        or bool(to_publish)
        or bool(to_deactivate)
        or bool(to_reactivate)
        or store.files_for_ref(INDEXED_REF) != file_map
        or record.get("head") != recorded_head
        or record.get("graph_tag") != graph_tag
        or record.get("graph_digest") != new_digest
    )
    generation = store.generation()

    # ---- 4. publish: ONE transaction; COMMIT is the publication point
    publish_started = time.perf_counter()
    with store.transaction():
        stats.chunks_added = store.publish_staged(to_publish)
        store.set_blobs_active(to_deactivate, active=False)
        store.set_blobs_active(to_reactivate, active=True)
        store.map_files(INDEXED_REF, file_map)
        write_graph(store, symbols, edges)
        store.set_meta("last_sync", datetime.now(timezone.utc).isoformat())
        store.set_meta("last_sync_head", recorded_head)
        if changed:
            generation += 1
            store.write_publication(generation, recorded_head, graph_tag, new_digest)
    stats.publish_seconds = time.perf_counter() - publish_started
    stats.generation = generation
    stats.generation_advanced = changed
