"""Paired graph-expansion measurement factories (issue #8, R05).

``eval/run_eval.py --mode all`` compares hybrid / bm25 / vector; it never
toggles graph expansion. These two factories build the PRODUCTION hybrid
pipeline exactly as ``build_eval_retriever(repo, "hybrid")`` does, differing
in one setting only — ``RetrievalConfig.expansion_enabled`` — so the
expansion delta can be measured through the real retriever on any revision:

    PYTHONPATH=tests/support python eval/run_eval.py --repo <fixture> \
        --mode hybrid --retriever expansion_factories:expansion_on
    PYTHONPATH=tests/support python eval/run_eval.py --repo <fixture> \
        --mode hybrid --retriever expansion_factories:expansion_off

The file deliberately uses only APIs that exist on the pre-#8 base commit, so
the SAME file drives both revisions of a before/after comparison.
"""

from __future__ import annotations

from pathlib import Path

from codesherpa.gitlayer.sync import default_db_path, sync
from codesherpa.retrieve.config import RetrievalConfig
from codesherpa.retrieve.evalfactory import _wire
from codesherpa.retrieve.retriever import HybridRetriever
from codesherpa.retrieve.warm import embed_index
from codesherpa.store.sqlite_store import SQLiteIndexStore


def _build(repo_path: str, expansion: bool) -> HybridRetriever:
    root = Path(repo_path)
    sync(root)
    store = SQLiteIndexStore(default_db_path(root.resolve()))
    config = RetrievalConfig(expansion_enabled=expansion)
    embedder = _wire(store, config)
    embed_index(store, config=config, engine=embedder)
    return HybridRetriever(store, embedder, config=config)


def expansion_on(repo_path: str, mode: str = "hybrid") -> HybridRetriever:
    return _build(repo_path, True)


def expansion_off(repo_path: str, mode: str = "hybrid") -> HybridRetriever:
    return _build(repo_path, False)
