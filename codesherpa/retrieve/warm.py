"""Index-wide embedding pass — owned by ``sherpa init`` / ``sherpa sync``.

Concurrency model (issue #8, DECISIONS D53)
-------------------------------------------
:func:`embed_index` is THE embedding writer: the CLI, the eval factory and the
tests all go through it, so exclusion lives here, on ``<db>.embed.lock``.

* Exactly one acquisition per pass. Foreground callers block
  (``wait=True``); git-hook callers try once and skip (``wait=False``) so a
  hook never stalls ``git`` behind someone else's embedding run.
* Race-free handoff: a holder that could make progress re-counts the missing
  vectors AFTER releasing the lock. A caller that skipped did so because the
  lock was held after its chunks were published, so that later count sees
  them: the holder either re-acquires and embeds them, or finds a newer
  holder bound by the same rule.
* Model inference never runs inside a transaction; each batch's vectors are
  written in one short transaction, and the sync lock is never held here.
* Completion contract: outstanding work is finished by the next successful
  ELIGIBLE pass — there is no time bound. *Missing vectors* are completed by
  any pass that has the model locally (a foreground pass may download it);
  *pending invalidation* (stored ``embed_tag`` != current) only by a
  foreground pass, because hooks defer it. :func:`embedding_state` reports
  the two states separately.

The MCP server must NEVER compute chunk embeddings or download models inside
its startup/handshake (Phase 5 hardening): init/sync call :func:`embed_index`
up front, and the server only *reports* a warming status while embeddings are
missing (sherpa/mcp_server/server.py).

The embedding cache is keyed by chunk identity, which is content-addressed —
but the *vectors* additionally depend on the model and on the exact text fed
to it. :func:`embedding_tag` captures both; :func:`ensure_embedding_compat`
wipes stale vectors when the tag changes (switching ``embed_model`` in
config, or a bump of :data:`EMBED_TEXT_VERSION`) so one index never mixes
vector spaces.
"""

from __future__ import annotations

import contextlib
import enum
from collections.abc import Callable
from pathlib import Path
from typing import Optional

from codesherpa.contracts.index_contract import IndexStore
from codesherpa.contracts.types import Chunk
from codesherpa.embed.engine import EmbeddingEngine, model_is_cached

__all__ = [
    "EMBED_TEXT_VERSION",
    "embedding_tag",
    "active_chunks",
    "missing_embeddings",
    "ensure_embedding_compat",
    "invalidation_pending",
    "embedding_state",
    "embed_lock_path",
    "embed_index",
]

EMBED_TEXT_VERSION = 2
"""Version of the text handed to the embedder (EmbeddingEngine.chunk_text).
Bump whenever that text changes shape so cached vectors are recomputed.
v2 (D45): Go receiver breadcrumb labels became package-qualified
(`(goexport.Store)`) — on first sync after upgrade, indexes wipe stale
vectors and re-embed (one-time; minutes to tens of minutes with index
size)."""

Progress = Callable[[int, int], None]
"""progress(done, total) — called before the first batch and after each one."""


def embedding_tag(model_name: str) -> str:
    return f"{model_name}|text=v{EMBED_TEXT_VERSION}"


def active_chunks(store: IndexStore) -> list[Chunk]:
    """Every chunk of every active blob, in deterministic order."""
    return [
        chunk
        for blob in sorted(store.active_blobs())
        for chunk in store.chunks_for_blob(blob)
    ]


def missing_embeddings(store: IndexStore) -> int:
    """How many active chunks have no cached embedding yet."""
    conn = getattr(store, "conn", None)
    if conn is not None:
        return conn.execute(
            """
            SELECT COUNT(*)
            FROM chunks c
            JOIN blobs b ON b.blob_hash = c.blob_hash AND b.active = 1
            LEFT JOIN embeddings e ON e.chunk_id = c.chunk_id
            WHERE e.chunk_id IS NULL
            """
        ).fetchone()[0]
    return sum(
        1 for chunk in active_chunks(store) if store.get_embedding(chunk.chunk_id) is None
    )


def ensure_embedding_compat(store: IndexStore, tag: str) -> bool:
    """Wipe cached vectors when the embedding tag changed; returns True if wiped.

    A tag change means the stored vectors live in a different space (other
    model, other input text) — keeping them would silently mix spaces inside
    one KNN table. The wipe also clears the vec0 table and its pinned dim so
    a model with a different dimension can be indexed afterwards.

    The wipe and the new tag commit in ONE transaction (issue #8): a crash
    can never leave wiped vectors under the old tag, or old vectors under the
    new one.
    """
    current = store.get_meta("embed_tag")
    if current == tag:
        return False
    conn = getattr(store, "conn", None)
    if current is not None and conn is None:
        raise RuntimeError(
            "embedding tag changed but this store cannot clear stale vectors; "
            f"stored={current!r} requested={tag!r}"
        )
    transaction = getattr(store, "transaction", None)
    if transaction is not None:
        scope = transaction()
    elif conn is not None:
        scope = conn
    else:
        scope = contextlib.nullcontext()
    with scope:
        if current is not None:
            conn.execute("DELETE FROM embeddings")
            conn.execute("DROP TABLE IF EXISTS vec_chunks")
            conn.execute("DELETE FROM meta WHERE key = 'vec_dim'")
        store.set_meta("embed_tag", tag)
    return current is not None


def invalidation_pending(store: IndexStore, model_name: str) -> bool:
    """True when the stored embed tag differs from the current one — the
    next embedding pass will wipe and recompute EVERY vector (model change
    or EMBED_TEXT_VERSION bump)."""
    current = store.get_meta("embed_tag")
    return current is not None and current != embedding_tag(model_name)


def _tag_model(tag: Optional[str]) -> Optional[str]:
    if not tag:
        return None
    return tag.rpartition("|text=")[0] or tag


def embedding_state(store: IndexStore, model_name: Optional[str]) -> dict:
    """Observable embedding health of the published view (issue #8, O5).

    Two independent kinds of outstanding work, never conflated:

    * ``missing`` — active chunks with no vector. Cleared by any embedding
      pass that has the model available locally.
    * ``invalidation_pending`` — vectors exist but were produced under a
      different tag. Cleared only by a foreground ``sherpa sync``/``init``.

    ``compatible`` says whether the stored vectors may be searched with
    ``model_name`` at all: False when they come from a DIFFERENT MODEL (the
    query vector would live in another space — the dense channel must not be
    used). A text-format-only difference keeps the same space: usable, but
    reported as pending invalidation.
    """
    stored_tag = store.get_meta("embed_tag")
    stored_model = _tag_model(stored_tag)
    pending = (
        model_name is not None
        and stored_tag is not None
        and stored_tag != embedding_tag(model_name)
    )
    compatible = model_name is None or stored_model is None or stored_model == model_name
    return {
        "missing": missing_embeddings(store),
        "invalidation_pending": bool(pending),
        "compatible": bool(compatible),
        "stored_model": stored_model,
    }


def embed_lock_path(store: IndexStore) -> Optional[Path]:
    """Lock file guarding the embedding writer for ``store``'s database.

    ``None`` for stores that are not backed by a file (in-process test
    doubles): they cannot be shared between processes.
    """
    db_path = getattr(store, "db_path", None)
    if db_path is None:
        return None
    db_path = Path(db_path)
    return db_path.with_name(db_path.name + ".embed.lock")


class _Outcome(enum.Enum):
    DONE = "done"  # the pass ran to completion: no misses were left
    INVALIDATION_DEFERRED = "invalidation_deferred"  # guard: hooks never re-embed all
    MODEL_UNAVAILABLE = "model_unavailable"  # guard: hooks never download


def _run_pass(
    store: IndexStore,
    engine: EmbeddingEngine,
    progress: Optional[Progress],
    require_cached_model: bool,
    defer_invalidation: bool,
) -> _Outcome:
    """One embedding pass. The caller holds the embed lock."""
    if defer_invalidation and invalidation_pending(store, engine.model_name):
        # A tag change means a FULL wipe + re-embed (minutes to tens of
        # minutes). Hook-triggered quiet syncs must never absorb that
        # silently after a routine pull (plan review, adjustment 2): leave
        # the old vectors in place; the next FOREGROUND init/sync announces
        # the reason and does the work.
        return _Outcome.INVALIDATION_DEFERRED
    ensure_embedding_compat(store, embedding_tag(engine.model_name))
    first = True
    while True:
        misses = [
            chunk
            for chunk in active_chunks(store)
            if store.get_embedding(chunk.chunk_id) is None
        ]
        if not misses:
            return _Outcome.DONE
        if require_cached_model and not engine.has_local_encoder():
            return _Outcome.MODEL_UNAVAILABLE  # never download inside a hook
        total = len(misses)
        report = progress if first else None  # later rounds are small top-ups
        first = False
        if report is not None:
            report(0, total)
        for start in range(0, total, engine.batch_size):
            batch = misses[start : start + engine.batch_size]
            engine.embed_chunks(batch)
            if report is not None:
                report(min(start + len(batch), total), total)


def embed_index(
    store: IndexStore,
    *,
    config=None,
    engine: Optional[EmbeddingEngine] = None,
    progress: Optional[Progress] = None,
    require_cached_model: bool = False,
    defer_invalidation: bool = False,
    wait: bool = True,
) -> int:
    """Embed every active chunk that lacks a vector; returns the number computed.

    Incremental by construction: the permanent cache means re-runs only pay
    for genuinely new chunks. ``require_cached_model=True`` makes this a no-op
    when the model is not on disk yet — git hooks use it so a hook never
    triggers a model download (first downloads belong to ``sherpa init``).

    ``wait`` — what to do when another process is already embedding this
    index: block until it is done (default; foreground and eval callers), or
    return 0 immediately (hooks). See the module docstring for why skipping is
    safe.
    """
    from codesherpa.gitlayer.lock import FileLock
    from codesherpa.retrieve.config import RetrievalConfig  # local: avoid cycles

    cfg = config or RetrievalConfig()
    if engine is None:
        engine = EmbeddingEngine(
            store,
            cfg.embed_model,
            batch_size=cfg.embed_batch_size,
            cache_dir=cfg.model_cache_dir,
            trust_remote_code=cfg.embed_trust_remote_code,
        )
    before = engine.computed_count
    lock_path = embed_lock_path(store)
    if lock_path is None:
        _run_pass(store, engine, progress, require_cached_model, defer_invalidation)
        return engine.computed_count - before

    lock = FileLock(lock_path, timeout=None)
    # -- the ONLY entry acquisition
    if wait:
        lock.acquire()
    elif not lock.try_acquire():
        return 0  # the current holder inherits our chunks (post-release check)
    # invariant: the lock is held at the top of every iteration
    while True:
        try:
            outcome = _run_pass(
                store, engine, progress, require_cached_model, defer_invalidation
            )
        finally:
            lock.release()
        if outcome is not _Outcome.DONE:
            break  # guard-limited: nothing more THIS caller may do
        # Counted AFTER the release: sees anything published by a process
        # that found the lock busy and skipped.
        if _missing_after_release(store) == 0:
            break
        if not lock.try_acquire():
            break  # a newer holder inherits the obligation
        # re-acquired: straight back to the top with the lock held
    return engine.computed_count - before


def _missing_after_release(store: IndexStore) -> int:
    """The post-release miss count (a seam the handoff tests hook)."""
    return missing_embeddings(store)
