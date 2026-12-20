"""Reader boundary helpers: the *published view* (issue #8, DECISIONS D53).

Retrieval, graph and MCP code depend only on the frozen ``IndexStore`` ABC,
which has no notion of transactions. These helpers give that code a
consistent view anyway, by duck-typing the concrete store's
``read_snapshot()``: every statement issued inside ``published_view(store)``
sees one publication — activation, file mapping, graph and sync metadata as
committed together by a single sync. Stores without snapshots (in-memory test
doubles) get a null context; they are single-writer by construction.

Nested use is a pass-through, so wrapping at several layers (MCP dispatch →
retriever → symbol graph) is safe and cheap.
"""

from __future__ import annotations

import contextlib
import functools
from typing import Any, Callable, ContextManager, TypeVar

__all__ = ["published_view", "in_published_view", "blob_is_active"]

F = TypeVar("F", bound=Callable[..., Any])


def published_view(store: Any) -> ContextManager[None]:
    """One consistent read snapshot of ``store`` (no-op if unsupported)."""
    snapshot = getattr(store, "read_snapshot", None)
    if snapshot is None:
        return contextlib.nullcontext()
    return snapshot()


def in_published_view(method: F) -> F:
    """Run a method of an object holding ``self._store`` in one snapshot."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with published_view(self._store):
            return method(self, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


def blob_is_active(store: Any, blob_hash: str) -> bool:
    """Is ``blob_hash`` part of the published view?"""
    probe = getattr(store, "is_blob_active", None)
    if probe is not None:
        return bool(probe(blob_hash))
    return blob_hash in store.active_blobs()
