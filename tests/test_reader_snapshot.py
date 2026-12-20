"""Issue #8 (D5, F02): every reader sees ONE complete published generation.

The interleavings are deterministic: a publication is forced into the middle
of a read operation by hooking the reader's first store call, instead of
racing threads and hoping.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from codesherpa.cli import main as cli_main
from codesherpa.embed.engine import EmbeddingEngine
from codesherpa.gitlayer.sync import sync
from codesherpa.graph.view import SymbolGraph
from codesherpa.mcp_server.server import create_server
from codesherpa.retrieve import HybridRetriever, RetrievalConfig
from codesherpa.store.sqlite_store import SQLiteIndexStore
from tests.support.issue8 import (
    FailOnce,
    clone_fixture,
    commit_files,
    git,
    head,
    py_module,
)

SYMBOL = "snapx_entry"


def _retriever(store: SQLiteIndexStore) -> HybridRetriever:
    config = RetrievalConfig()
    config.rerank_enabled = False
    engine = EmbeddingEngine(store, "stub", encoder=lambda texts: [[1.0, 0.0]] * len(texts))
    return HybridRetriever(store, engine, config=config)


@pytest.fixture()
def env(miniproject: Path, tmp_path: Path):
    """Repo at commit A (defines SYMBOL, called from snapx_caller), indexed
    in the default location; ``to_b()`` removes both files and re-syncs."""
    repo = clone_fixture(miniproject, tmp_path / "repo")
    (repo / ".gitignore").write_text(".sherpa/\n")
    commit_files(
        repo,
        {
            "pyserver/snapx.py": py_module("snapx"),
            "pyserver/snapx_caller.py": (
                "from pyserver.snapx import snapx_entry\n\n\n"
                "def snapx_caller() -> int:\n    return snapx_entry(2)\n"
            ),
            ".gitignore": ".sherpa/\n",
        },
        "commit A: snapx",
    )
    db = repo / ".sherpa" / "index.db"
    sync(repo)
    commit_a = head(repo)

    def to_b() -> str:
        commit_files(
            repo,
            {"pyserver/snapx.py": None, "pyserver/snapx_caller.py": None},
            "commit B: remove snapx",
        )
        sync(repo)
        return head(repo)

    return repo, db, commit_a, to_b


def _publish_during_first(store: SQLiteIndexStore, method: str, action) -> None:
    """Run ``action`` (a whole sync) inside the first call of ``method``."""
    real = getattr(store, method)
    fired = []

    def hooked(*args, **kwargs):
        if not fired:
            fired.append(True)
            action()
        return real(*args, **kwargs)

    setattr(store, method, hooked)


def _call(server, tool: str, arguments: dict) -> dict:
    async def go():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            result = await session.call_tool(tool, arguments)
            assert not result.isError, result.content
            return json.loads(result.content[0].text)

    return anyio.run(go)


# ---------------------------------------------- one generation per operation


def test_store_snapshot_spans_a_whole_publication(env) -> None:
    _repo, db, commit_a, to_b = env
    store = SQLiteIndexStore(db)
    try:
        with store.read_snapshot():
            generation = store.generation()
            files_a = store.files_for_ref("HEAD")
            commit_b = to_b()  # a full publication commits meanwhile
            # everything still describes commit A, consistently
            assert store.get_meta("last_sync_head") == commit_a
            assert store.generation() == generation
            assert store.files_for_ref("HEAD") == files_a
            assert set(files_a.values()) == store.active_blobs()
            assert store.get_definitions(SYMBOL)
        assert store.get_meta("last_sync_head") == commit_b
        assert store.generation() == generation + 1
        assert store.get_definitions(SYMBOL) == []
        assert "pyserver/snapx.py" not in store.files_for_ref("HEAD")
    finally:
        store.close()


def test_direct_retriever_call_sees_one_generation(env) -> None:
    """HybridRetriever used as a library — no MCP server in front of it."""
    _repo, db, _a, to_b = env
    store = SQLiteIndexStore(db)
    try:
        retriever = _retriever(store)
        expected = [(r.chunk.chunk_id, r.rationale) for r in retriever.get_callers(SYMBOL)]
        assert expected

        # the publication lands after the call started, before its first read
        _publish_during_first(store, "get_definitions", to_b)
        during = [(r.chunk.chunk_id, r.rationale) for r in retriever.get_callers(SYMBOL)]
        assert during == expected  # not "target vanished halfway through"

        assert retriever.get_callers(SYMBOL) == []  # the next call sees B
    finally:
        store.close()


def test_search_router_path_sees_one_generation(env) -> None:
    _repo, db, _a, to_b = env
    store = SQLiteIndexStore(db)
    try:
        retriever = _retriever(store)
        expected = [r.chunk.chunk_id for r in retriever.search(SYMBOL).results]
        assert expected and retriever.last_search_path == "router"
        _publish_during_first(store, "get_definitions", to_b)
        assert [r.chunk.chunk_id for r in retriever.search(SYMBOL).results] == expected
    finally:
        store.close()


def test_symbol_graph_call_sees_one_generation(env) -> None:
    _repo, db, _a, to_b = env
    store = SQLiteIndexStore(db)
    try:
        graph = SymbolGraph(store)
        expected = [r.chunk.chunk_id for r in graph.get_callers(SYMBOL)]
        assert expected
        _publish_during_first(store, "get_definitions", to_b)
        assert [r.chunk.chunk_id for r in graph.get_callers(SYMBOL)] == expected
        assert graph.get_callers(SYMBOL) == []
    finally:
        store.close()


def test_mcp_tool_call_sees_one_generation(env) -> None:
    repo, db, commit_a, to_b = env
    store = SQLiteIndexStore(db)
    try:
        server = create_server(_retriever(store), repo, store=store)
        expected = _call(server, "get_definition", {"symbol": SYMBOL})["results"]
        assert expected

        _publish_during_first(store, "get_definitions", to_b)
        assert _call(server, "get_definition", {"symbol": SYMBOL})["results"] == expected

        # index_status: all fields from one snapshot
        store2 = SQLiteIndexStore(db)
        try:
            files_b = len(store2.files_for_ref("HEAD"))
        finally:
            store2.close()
        status = _call(server, "index_status", {})
        assert status["indexed_files"] == files_b
        assert status["last_sync_head"] == head(repo)[:12]
        assert status["stale"] is False and status["generation"] >= 2
    finally:
        store.close()


def test_overlapping_mcp_calls_during_publications_each_see_one_generation(env) -> None:
    """Concurrent client calls while a writer publishes back and forth. Each
    index_status must be internally consistent: the file count belongs to
    the head it reports."""
    repo, db, commit_a, to_b = env
    commit_b = to_b()
    expected = {}
    for commit in (commit_a, commit_b):
        git(repo, "checkout", "-q", commit)
        sync(repo)
        probe = SQLiteIndexStore(db)
        expected[commit[:12]] = len(probe.files_for_ref("HEAD"))
        probe.close()
    assert len(set(expected.values())) == 2

    stop = threading.Event()
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            flip = [commit_a, commit_b]
            i = 0
            while not stop.is_set():
                git(repo, "checkout", "-q", flip[i % 2])
                sync(repo)
                i += 1
        except BaseException as exc:  # pragma: no cover - failure reporting
            errors.append(exc)

    store = SQLiteIndexStore(db)
    server = create_server(_retriever(store), repo, store=store)
    seen: list[dict] = []

    async def go():
        async with create_connected_server_and_client_session(server._mcp_server) as session:
            async def one():
                result = await session.call_tool("index_status", {})
                assert not result.isError, result.content
                seen.append(json.loads(result.content[0].text))

            for _ in range(12):
                async with anyio.create_task_group() as group:
                    for _ in range(5):
                        group.start_soon(one)

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        anyio.run(go)
    finally:
        stop.set()
        thread.join(120)
        store.close()
    assert not errors, errors
    assert len(seen) == 60
    for status in seen:
        assert status["indexed_files"] == expected[status["last_sync_head"]], status
    assert len({s["last_sync_head"] for s in seen}) >= 1


# ------------------------------------------------ expand: active-only (O3)


def test_expand_never_serves_deactivated_or_unpublished_chunks(env, monkeypatch) -> None:
    repo, db, _a, to_b = env
    store = SQLiteIndexStore(db)
    try:
        retriever = _retriever(store)
        server = create_server(retriever, repo, store=store)
        handle = retriever.get_definition(SYMBOL)[0].expand_id
        assert retriever.expand(handle) is not None
        assert "code" in _call(server, "expand", {"expand_id": handle})

        to_b()  # snapx.py is gone: the handle is stale

        assert retriever.expand(handle) is None
        payload = _call(server, "expand", {"expand_id": handle})
        assert payload["error"] == "stale expand_id"
        assert "code" not in payload and "re-run" in payload["hint"]
        assert store.get_chunk(handle) is not None  # retained as cache only

        # an id that never existed is told apart
        assert _call(server, "expand", {"expand_id": "f" * 40 + ":0:9"})["error"] == (
            "unknown expand_id"
        )

        # a chunk that is merely STAGED (failed sync) is not expandable at all
        commit_files(repo, {"pyserver/staged_only.py": py_module("staged_only")}, "C")
        with monkeypatch.context() as patch:
            patch.setattr(
                SQLiteIndexStore, "publish_staged", FailOnce(SQLiteIndexStore.publish_staged)
            )
            with pytest.raises(RuntimeError):
                sync(repo)
        staged_id = store.conn.execute("SELECT chunk_id FROM staged_chunks LIMIT 1").fetchone()[0]
        assert retriever.expand(staged_id) is None
        assert _call(server, "expand", {"expand_id": staged_id})["error"] == "unknown expand_id"
    finally:
        store.close()


# --------------------------------------- generation-dependent cached state


def test_small_index_weight_follows_the_published_generation(env, monkeypatch) -> None:
    repo, db, _a, _to_b = env
    store = SQLiteIndexStore(db)
    try:
        active = len(store.active_blobs())
        monkeypatch.setattr(RetrievalConfig, "SMALL_INDEX_ACTIVE_BLOBS", active)
        retriever = _retriever(store)
        assert retriever._blend_vector_weight == 4.0  # "small" at construction

        commit_files(repo, {"pyserver/grow.py": py_module("grow")}, "grow past the threshold")
        sync(repo)
        retriever.search("grow_entry")  # any public call refreshes
        assert retriever._blend_vector_weight == 1.0
    finally:
        store.close()


# ------------------------------------------- status: published vs cache (F02)


def _status(repo: Path, capsys) -> str:
    cwd = os.getcwd()
    os.chdir(repo)
    try:
        assert cli_main(["status"]) == 0
    finally:
        os.chdir(cwd)
    return capsys.readouterr().out


def _line(text: str, label: str) -> str:
    return next(line for line in text.splitlines() if line.startswith(label))


def test_status_separates_published_counts_from_cache(env, monkeypatch, capsys) -> None:
    repo, db, _a, _to_b = env
    before = _status(repo, capsys)
    assert "staged:" not in before
    assert "sync lock free" in before and "embed lock free" in before
    assert "STALE" not in before

    commit_files(repo, {"pyserver/pending.py": py_module("pending")}, "pending")
    with monkeypatch.context() as patch:
        patch.setattr(
            SQLiteIndexStore, "publish_staged", FailOnce(SQLiteIndexStore.publish_staged)
        )
        with pytest.raises(RuntimeError):
            sync(repo)
    after = _status(repo, capsys)

    # the published numbers did not move...
    for label in ("files@HEAD:", "blobs:", "chunks:", "symbols:", "generation:", "head:"):
        assert _line(after, label) == _line(before, label)
    # ...the unfinished sync is reported as cache, and staleness honestly (O8)
    assert _line(after, "staged:").split()[1] == "1"
    assert "STALE" in after and head(repo) in after


def test_index_status_reports_staleness_when_head_moved(env) -> None:
    repo, db, commit_a, _to_b = env
    store = SQLiteIndexStore(db)
    try:
        server = create_server(_retriever(store), repo, store=store)
        assert _call(server, "index_status", {})["stale"] is False
        commit_files(repo, {"pyserver/unsynced.py": py_module("unsynced")}, "not synced")
        status = _call(server, "index_status", {})
        assert status["stale"] is True
        assert status["last_sync_head"] == commit_a[:12] != status["head"]
        assert "sherpa sync" in status["stale_hint"]
    finally:
        store.close()
