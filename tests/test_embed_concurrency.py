"""Issue #8 (D10, F03, R03, O5): the embedding writer.

* exclusion lives in ``embed_index`` — the one boundary every embedding
  writer goes through;
* exactly one lock acquisition per pass, with a race-free handoff (the holder
  re-counts misses AFTER releasing);
* completion contract: the next successful ELIGIBLE pass finishes the work;
  *missing vectors* and *pending invalidation* are separate, observable
  states;
* vectors from another model are never searched (no mixed identities).
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from codesherpa.embed.engine import EmbeddingEngine
from codesherpa.gitlayer.lock import FileLock, lock_state
from codesherpa.mcp_server.server import create_server
from codesherpa.retrieve import HybridRetriever, RetrievalConfig
from codesherpa.retrieve import warm
from codesherpa.retrieve.warm import (
    embed_index,
    embed_lock_path,
    embedding_state,
    embedding_tag,
    missing_embeddings,
)
from codesherpa.store.sqlite_store import SQLiteIndexStore
from tests.support.factories import make_chunk

_DIM = 8


def _blob(i: int) -> str:
    return f"{i:040x}"


def _publish(store: SQLiteIndexStore, start: int, count: int) -> None:
    """Publish ``count`` one-chunk blobs as a sync would (active)."""
    for i in range(start, start + count):
        blob = _blob(i)
        store.add_blob(blob, "python", 20)
        store.add_chunks(
            [make_chunk(blob_hash=blob, byte_end=20, code=f"def f{i}(): return {i}\n",
                        breadcrumb=f"m{i}.py :: module :: def f{i}()")]
        )


class Counting:
    """Thread-safe counting encoder; records every text it was asked for."""

    def __init__(self, dim: int = _DIM, fail_on_call: int | None = None) -> None:
        self.dim = dim
        self.texts: list[str] = []
        self.calls = 0
        self.fail_on_call = fail_on_call
        self._guard = threading.Lock()

    def __call__(self, texts: list[str]) -> list[list[float]]:
        with self._guard:
            self.calls += 1
            if self.fail_on_call is not None and self.calls == self.fail_on_call:
                raise RuntimeError("encoder interrupted")
            self.texts.extend(texts)
        return [[float(len(t) % 7 + 1)] * self.dim for t in texts]


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    return tmp_path / "index.db"


@pytest.fixture()
def store(db: Path):
    s = SQLiteIndexStore(db)
    yield s
    s.close()


def _engine(store, encoder, model: str = "model-a", batch: int = 4) -> EmbeddingEngine:
    return EmbeddingEngine(store, model, encoder=encoder, batch_size=batch)


# ------------------------------------------------------------- lost wakeup


def test_publication_between_final_miss_check_and_release_is_embedded(store, db, monkeypatch) -> None:
    """F03. Holder A finds no misses; B publishes and, finding the embed
    lock busy, skips; A releases. A's post-release count must catch B's
    chunks — otherwise they stay unembedded until some later trigger."""
    _publish(store, 0, 6)
    encoder = Counting()
    real_active = warm.active_chunks
    other = SQLiteIndexStore(db)
    lock_path = embed_lock_path(store)
    injected: list[bool] = []

    def active_chunks_then_publish(target):
        chunks = real_active(target)
        all_done = all(target.get_embedding(c.chunk_id) is not None for c in chunks)
        if all_done and not injected:
            injected.append(True)
            # "B": publishes, then finds the lock held and skips
            _publish(other, 100, 3)
            assert embed_index(other, engine=_engine(other, Counting()), wait=False) == 0
            assert lock_state(lock_path).startswith("held")
        return chunks

    monkeypatch.setattr(warm, "active_chunks", active_chunks_then_publish)
    try:
        computed = embed_index(store, engine=_engine(store, encoder))
    finally:
        other.close()

    assert injected
    assert computed == 9
    assert missing_embeddings(store) == 0
    assert lock_state(lock_path) == "free"


def test_exactly_one_acquisition_per_pass(store, db, monkeypatch) -> None:
    """R03. acquire → pass → release, and after a successful post-release
    re-acquire the next pass runs WITHOUT acquiring again."""
    _publish(store, 0, 3)
    events: list[str] = []
    real_acquire, real_try, real_release = FileLock.acquire, FileLock.try_acquire, FileLock.release

    def acquire(self):
        real_acquire(self)
        events.append("acquire")

    def try_acquire(self):
        got = real_try(self)
        events.append(f"try_acquire:{got}")
        return got

    def release(self):
        if self.held:
            events.append("release")
        real_release(self)

    monkeypatch.setattr(FileLock, "acquire", acquire)
    monkeypatch.setattr(FileLock, "try_acquire", try_acquire)
    monkeypatch.setattr(FileLock, "release", release)

    real_pass = warm._run_pass
    passes = []
    other = SQLiteIndexStore(db)

    def run_pass(target, *args, **kwargs):
        passes.append(len(events))
        outcome = real_pass(target, *args, **kwargs)
        if len(passes) == 1:
            _publish(other, 200, 2)  # arrives after this pass's final check
        return outcome

    monkeypatch.setattr(warm, "_run_pass", run_pass)
    try:
        embed_index(store, engine=_engine(store, Counting()))
    finally:
        other.close()

    assert events == ["acquire", "release", "try_acquire:True", "release"]
    assert len(passes) == 2
    assert missing_embeddings(store) == 0


def test_no_reacquisition_when_nothing_is_missing(store, monkeypatch) -> None:
    _publish(store, 0, 3)
    tries: list[bool] = []
    real_try = FileLock.try_acquire
    monkeypatch.setattr(
        FileLock, "try_acquire", lambda self: tries.append(True) or real_try(self)
    )
    assert embed_index(store, engine=_engine(store, Counting())) == 3
    assert tries == []


# ------------------------------------------------------- competing callers


def test_hook_caller_skips_while_another_process_embeds(store, db) -> None:
    _publish(store, 0, 4)
    holder = FileLock(embed_lock_path(store))
    holder.acquire()
    try:
        started = time.monotonic()
        encoder = Counting()
        assert embed_index(store, engine=_engine(store, encoder), wait=False) == 0
        assert time.monotonic() - started < 1.0
        assert encoder.calls == 0 and missing_embeddings(store) == 4
    finally:
        holder.release()


def test_foreground_caller_waits_then_completes(store, db) -> None:
    _publish(store, 0, 4)
    holder = FileLock(embed_lock_path(store))
    holder.acquire()
    threading.Timer(0.4, holder.release).start()
    started = time.monotonic()
    assert embed_index(store, engine=_engine(store, Counting())) == 4
    assert time.monotonic() - started >= 0.3
    assert missing_embeddings(store) == 0


def test_competing_direct_callers_encode_every_chunk_exactly_once(store, db) -> None:
    """Two writers that do NOT go through the CLI (the eval-factory route)."""
    _publish(store, 0, 40)
    encoder = Counting()
    barrier = threading.Barrier(3)
    errors: list[BaseException] = []

    def run() -> None:
        own = SQLiteIndexStore(db)
        try:
            barrier.wait()
            embed_index(own, engine=_engine(own, encoder))
        except BaseException as exc:  # pragma: no cover - failure reporting
            errors.append(exc)
        finally:
            own.close()

    threads = [threading.Thread(target=run) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not errors, errors
    assert len(encoder.texts) == 40 and len(set(encoder.texts)) == 40
    assert missing_embeddings(store) == 0


# ------------------------------------------------- interruption and recovery


def test_interrupted_batch_keeps_completed_batches_and_releases_the_lock(store) -> None:
    _publish(store, 0, 10)
    with pytest.raises(RuntimeError, match="interrupted"):
        embed_index(store, engine=_engine(store, Counting(fail_on_call=2)))
    assert missing_embeddings(store) == 6  # the first batch of 4 survived
    assert lock_state(embed_lock_path(store)) == "free"
    assert not store.conn.in_transaction

    assert embed_index(store, engine=_engine(store, Counting())) == 6
    assert missing_embeddings(store) == 0


def test_batch_vectors_commit_together_and_inference_runs_outside_transactions(store) -> None:
    _publish(store, 0, 8)
    in_tx_during_inference: list[bool] = []

    def encoder(texts):
        in_tx_during_inference.append(store.conn.in_transaction)
        return [[1.0] * _DIM for _ in texts]

    writes_in_tx: list[bool] = []
    real_put = store.put_embedding

    def put(chunk_id, vector, model):
        writes_in_tx.append(store.in_transaction)
        return real_put(chunk_id, vector, model)

    store.put_embedding = put
    embed_index(store, engine=_engine(store, encoder))
    assert in_tx_during_inference == [False, False]
    assert writes_in_tx == [True] * 8


def test_abandoned_embed_lock_file_does_not_block(store) -> None:
    """A holder that was killed leaves its lock file; it holds nothing."""
    _publish(store, 0, 3)
    embed_lock_path(store).write_text("sherpa-lock-v2 999999 0\n")
    assert embed_index(store, engine=_engine(store, Counting()), wait=False) == 3
    assert missing_embeddings(store) == 0


def test_tag_invalidation_is_atomic(store, monkeypatch) -> None:
    """The wipe and the new tag commit together or not at all."""
    _publish(store, 0, 5)
    embed_index(store, engine=_engine(store, Counting(), model="model-a"))
    real_set_meta = SQLiteIndexStore.set_meta

    def failing_set_meta(self, key, value):
        if key == "embed_tag":
            raise RuntimeError("crash between wipe and tag")
        return real_set_meta(self, key, value)

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteIndexStore, "set_meta", failing_set_meta)
        with pytest.raises(RuntimeError, match="crash between"):
            embed_index(store, engine=_engine(store, Counting(), model="model-b"))
    # rolled back: old vectors AND old tag, still consistent with each other
    assert store.get_meta("embed_tag") == embedding_tag("model-a")
    assert missing_embeddings(store) == 0
    assert store.get_meta("vec_dim") is not None or not store._vec_enabled
    assert lock_state(embed_lock_path(store)) == "free"

    assert embed_index(store, engine=_engine(store, Counting(), model="model-b")) == 5
    assert store.get_meta("embed_tag") == embedding_tag("model-b")


# ----------------------------------- completion contract: eligibility (R03)


def test_guard_limited_hooks_leave_missing_vectors_until_an_eligible_pass(store, tmp_path) -> None:
    """*Missing vectors*: hooks may not download a model. However many hook
    passes run, the state stays pending and visible; the next pass that HAS
    the model completes it."""
    _publish(store, 0, 5)
    uncached = EmbeddingEngine(store, "nobody/not-downloaded", cache_dir=tmp_path / "models")
    assert not uncached.has_local_encoder()
    for _ in range(3):
        assert embed_index(
            store, engine=uncached, require_cached_model=True, defer_invalidation=True,
            wait=False,
        ) == 0
        state = embedding_state(store, "nobody/not-downloaded")
        assert state["missing"] == 5
        assert state["invalidation_pending"] is False
    assert lock_state(embed_lock_path(store)) == "free"

    eligible = _engine(store, Counting(), model="nobody/not-downloaded")
    assert embed_index(store, engine=eligible, require_cached_model=True) == 5
    state = embedding_state(store, "nobody/not-downloaded")
    assert state == {
        "missing": 0, "invalidation_pending": False, "compatible": True,
        "stored_model": "nobody/not-downloaded",
    }


def test_guard_limited_hooks_leave_invalidation_pending_until_foreground(store, monkeypatch) -> None:
    """*Pending invalidation* is a different state with different
    eligibility: hooks (which HAVE the model) still defer it; only a
    foreground pass re-embeds. Old vectors stay in place meanwhile."""
    _publish(store, 0, 5)
    embed_index(store, engine=_engine(store, Counting(), model="model-a"))
    monkeypatch.setattr(warm, "EMBED_TEXT_VERSION", warm.EMBED_TEXT_VERSION + 1)

    hook_encoder = Counting()
    for _ in range(3):
        assert embed_index(
            store, engine=_engine(store, hook_encoder, model="model-a"),
            require_cached_model=True, defer_invalidation=True, wait=False,
        ) == 0
        state = embedding_state(store, "model-a")
        assert state["invalidation_pending"] is True
        assert state["missing"] == 0  # NOT reported as missing vectors
        assert state["compatible"] is True  # same model, older text format
    assert hook_encoder.calls == 0

    assert embed_index(store, engine=_engine(store, Counting(), model="model-a")) == 5
    state = embedding_state(store, "model-a")
    assert state["invalidation_pending"] is False and state["missing"] == 0


def test_new_chunks_while_invalidation_is_deferred_stay_missing_and_visible(store, monkeypatch) -> None:
    _publish(store, 0, 3)
    embed_index(store, engine=_engine(store, Counting(), model="model-a"))
    monkeypatch.setattr(warm, "EMBED_TEXT_VERSION", warm.EMBED_TEXT_VERSION + 1)
    _publish(store, 50, 2)
    assert embed_index(
        store, engine=_engine(store, Counting(), model="model-a"),
        require_cached_model=True, defer_invalidation=True, wait=False,
    ) == 0
    state = embedding_state(store, "model-a")
    assert state["invalidation_pending"] is True and state["missing"] == 2
    assert embed_index(store, engine=_engine(store, Counting(), model="model-a")) == 5
    assert embedding_state(store, "model-a")["missing"] == 0


# ------------------------------- never mix embedding identities (O5 guard)


def _exploding_encoder(_texts):
    raise AssertionError("the dense channel must not be used")


def _retriever(store, model: str, encoder) -> HybridRetriever:
    config = RetrievalConfig()
    config.rerank_enabled = False
    config.embed_model = model
    return HybridRetriever(store, EmbeddingEngine(store, model, encoder=encoder), config=config)


def _call(server, tool: str, arguments: dict) -> dict:
    async def go():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            result = await session.call_tool(tool, arguments)
            assert not result.isError, result.content
            return json.loads(result.content[0].text)

    return anyio.run(go)


def test_incompatible_model_disables_the_dense_channel(store, tmp_path) -> None:
    """Vectors written by model-a must never be compared with a model-b
    query vector: lexical/symbol channels answer, and the state is reported."""
    _publish(store, 0, 6)
    embed_index(store, engine=_engine(store, Counting(dim=8), model="model-a"))

    retriever = _retriever(store, "model-b", _exploding_encoder)
    packed = retriever.search("return value of the function")  # dense path
    assert retriever.last_search_path == "dense"
    assert packed.results  # BM25 still answers
    assert all(r.source.value != "vector" for r in packed.results)

    state = embedding_state(store, "model-b")
    assert state["compatible"] is False and state["stored_model"] == "model-a"

    server = create_server(retriever, tmp_path, store=store)
    payload = _call(server, "search_code", {"query": "return value of the function"})
    assert payload["embeddings"]["state"] == "incompatible"
    assert payload["results"]
    assert _call(server, "index_status", {})["embeddings"]["state"] == "incompatible"


def test_same_model_text_format_staleness_keeps_the_dense_channel(store, tmp_path, monkeypatch) -> None:
    """Same model, older embedding-text version: the vectors live in the
    SAME space — still searched, but reported as stale."""
    _publish(store, 0, 6)
    embed_index(store, engine=_engine(store, Counting(dim=8), model="model-a"))
    monkeypatch.setattr(warm, "EMBED_TEXT_VERSION", warm.EMBED_TEXT_VERSION + 1)

    query_encoder = Counting(dim=8)
    retriever = _retriever(store, "model-a", query_encoder)
    packed = retriever.search("return value of the function")
    assert query_encoder.calls == 1  # the dense channel ran
    assert packed.results

    server = create_server(retriever, tmp_path, store=store)
    payload = _call(server, "search_code", {"query": "return value of the function"})
    assert payload["embeddings"]["state"] == "stale"
    assert "warming" not in payload  # not conflated with missing vectors
    status = _call(server, "index_status", {})
    assert status["embeddings"]["state"] == "stale" and status["missing_embeddings"] == 0


def test_current_embeddings_carry_no_notice(store, tmp_path) -> None:
    _publish(store, 0, 4)
    embed_index(store, engine=_engine(store, Counting(dim=8), model="model-a"))
    retriever = _retriever(store, "model-a", Counting(dim=8))
    server = create_server(retriever, tmp_path, store=store)
    assert "embeddings" not in _call(server, "search_code", {"query": "function value"})
    assert "embeddings" not in _call(server, "index_status", {})


def test_vector_hits_stay_restricted_to_active_blobs(store) -> None:
    _publish(store, 0, 4)
    embed_index(store, engine=_engine(store, Counting(dim=8), model="model-a"))
    store.set_blobs_active([_blob(0), _blob(1)], active=False)
    hits = {cid.split(":")[0] for cid, _ in store.vector_search([1.0] * 8, limit=50)}
    assert hits and hits <= {_blob(2), _blob(3)}
