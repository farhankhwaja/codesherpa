"""Write-side graph indexing, called from ``gitlayer.sync`` (CLAUDE.md §7.3).

Symbols and edges are a *global* function of the active file mapping: adding
one file can change how another file's calls resolve (same-package and
uniqueness rules), and module names/packages derive from paths. Appending
rows per new blob therefore can never keep incremental == rebuild. Instead,
the graph tables are recomputed from the full active set and REPLACED on
every sync — a pure function of (path -> blob -> bytes), so the Golden Test
holds by construction (DECISIONS.md D19).

What IS cacheable is tree-sitter pass 1. Definitions, call/reference sites and
imports are a pure function of (blob bytes, language) — path-independent — so
they are persisted per blob in ``graph_facts`` and replayed on later syncs
(D48). Only genuinely new blobs are read and parsed; the cross-file resolution
pass still runs over the full active set, which is what preserves correctness.
The cache is invalidated wholesale when ``extraction_tag()`` changes (payload
version, query-file edit, or grammar upgrade), mirroring ``embed_tag``.

Ownership note: this module is the write side of the indexing pipeline and
is invoked only by ``gitlayer.sync``, which is already bound to the concrete
:class:`SQLiteIndexStore` (it constructs it). The concrete-store access here
is the only such access in ``codesherpa/graph``; every query path (SymbolGraph,
MCP, retrieval) depends on the frozen ABC only.
"""

from __future__ import annotations

from typing import Callable

from codesherpa.contracts.types import Edge, SymbolNode
from codesherpa.graph.extract import (
    CachedFile,
    SourceFile,
    encode_facts,
    extract_project_cached,
    extraction_tag,
)
from codesherpa.graph.languages import language_for_path
from codesherpa.store.sqlite_store import SQLiteIndexStore

__all__ = ["prepare_graph", "sync_graph", "write_graph"]

_TAG_KEY = "graph_facts_tag"
_FACTS_BATCH = 256  # fresh pass-1 payloads staged per short transaction


def _ensure_facts_compat(store: SQLiteIndexStore) -> bool:
    """Drop cached facts when the extractor identity changed; True if wiped.

    A tag change means the persisted payloads were produced by a different
    extractor (payload version, query files, or grammar) — replaying them would
    silently yield symbols/edges that a rebuild would not produce.

    ``graph_facts_tag`` is CACHE compatibility metadata and nothing else: the
    wipe and the tag commit together, and the tag never takes part in deciding
    whether the published generation advances (issue #8 R01 — that is the
    publication record's job, written in the publish transaction).
    """
    tag = extraction_tag()
    current = store.get_meta(_TAG_KEY)
    if current == tag:
        return False
    with store.transaction():
        store.conn.execute("DELETE FROM graph_facts")
        store.set_meta(_TAG_KEY, tag)
    return current is not None


def _stage_facts(store: SQLiteIndexStore, rows: list[tuple[str, str, str]]) -> None:
    if not rows:
        return
    with store.transaction():
        store.conn.executemany(
            "INSERT OR REPLACE INTO graph_facts (blob_hash, language, facts) "
            "VALUES (?, ?, ?)",
            rows,
        )


def prepare_graph(
    store: SQLiteIndexStore,
    file_map: dict[str, str],
    read_blob: Callable[[str], bytes],
) -> tuple[list[SymbolNode], list[Edge]]:
    """Compute symbols/edges for ``file_map`` WITHOUT publishing them.

    Reads cached pass-1 facts, parses only blobs that have none (calling
    ``read_blob`` for exactly those), stages the fresh facts in short
    transactions — ``graph_facts`` is a writer-only, content-addressed cache
    no reader queries — and runs the cross-file resolution in memory. The
    symbols/edges tables are not touched: the caller publishes the result
    with :func:`write_graph` inside its publish transaction.

    Deterministic: identical inputs produce identical output, whether the
    facts came from the cache or from a fresh parse.
    """
    _ensure_facts_compat(store)

    entries: list[CachedFile] = []
    fresh: list[tuple[str, str, str]] = []  # (blob_hash, language, payload)
    seen: dict[tuple[str, str], str] = {}  # (blob, language) -> payload

    for path in sorted(file_map):
        language = language_for_path(path)
        if language is None:
            continue
        blob_hash = file_map[path]
        key = (blob_hash, language)
        payload = seen.get(key)
        if payload is None:
            row = store.conn.execute(
                "SELECT facts FROM graph_facts WHERE blob_hash = ? AND language = ?",
                (blob_hash, language),
            ).fetchone()
            if row is not None:
                payload = row[0]
            else:
                payload = encode_facts(
                    SourceFile(
                        path=path,
                        blob_hash=blob_hash,
                        language=language,
                        data=read_blob(blob_hash),
                    )
                )
                fresh.append((blob_hash, language, payload))
                if len(fresh) >= _FACTS_BATCH:
                    _stage_facts(store, fresh)
                    fresh = []
            seen[key] = payload
        entries.append(
            CachedFile(
                path=path, blob_hash=blob_hash, language=language, payload=payload
            )
        )
    _stage_facts(store, fresh)

    return extract_project_cached(entries)


def write_graph(
    store: SQLiteIndexStore, symbols: list[SymbolNode], edges: list[Edge]
) -> None:
    """Replace the symbols/edges tables as one unit (joins an outer txn)."""
    store.replace_graph(symbols, edges)


def sync_graph(
    store: SQLiteIndexStore,
    file_map: dict[str, str],
    read_blob: Callable[[str], bytes],
) -> tuple[int, int]:
    """Recompute AND write symbols/edges for the active mapping.

    Convenience wrapper (prepare + write); returns (n_symbols, n_edges).
    ``gitlayer.sync`` calls the two halves separately so the write lands in
    its single publish transaction.
    """
    symbols, edges = prepare_graph(store, file_map, read_blob)
    write_graph(store, symbols, edges)
    return len(symbols), len(edges)
