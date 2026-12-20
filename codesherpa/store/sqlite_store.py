"""SQLite implementation of the frozen ``IndexStore`` contract.

One database file (``.sherpa/index.db``) holds blobs, file mappings,
chunks (+ FTS5), symbols, edges, the embedding cache, and metadata — all
keyed by git blob hash. See ``schema.sql`` for the table documentation.

Concurrency and transactions (issue #8, DECISIONS D53)
------------------------------------------------------
* The connection runs with ``isolation_level=None``: sqlite3 never opens or
  commits a transaction implicitly. Every write goes through
  :meth:`SQLiteIndexStore.transaction` — ``BEGIN IMMEDIATE`` at the outermost
  level, a ``SAVEPOINT`` when nested — so a contract mutator called alone is
  self-committing, and the same mutator called inside an outer transaction
  joins it. That is what lets ``gitlayer.sync`` publish activation, the file
  mapping, the graph and the sync metadata as ONE atomic transaction.
* Readers use :meth:`SQLiteIndexStore.read_snapshot`: one WAL read
  transaction, so every statement of an operation sees the same publication.
* One connection belongs to one thread and carries one operation at a time
  (sqlite3's same-thread check stays on).
* Opening an existing database performs no write.
* Cross-process serialization of sync runs is the lockfile's job
  (``gitlayer.lock``); WAL + a busy timeout cover everything else.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
import struct
from collections.abc import Iterable, Iterator, Sequence
from itertools import islice
from pathlib import Path
from typing import Optional

from codesherpa.contracts.index_contract import IndexStore
from codesherpa.contracts.types import Chunk, Edge, EdgeKind, SymbolNode

SCHEMA_VERSION = "1"

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")

_SQLITE_MAX_VARS = 500  # stay well under SQLITE_MAX_VARIABLE_NUMBER

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")

_SCHEMA_OBJECT_RE = re.compile(
    r"CREATE\s+(?:VIRTUAL\s+TABLE|TABLE|INDEX)\s+IF\s+NOT\s+EXISTS\s+(\w+)",
    re.IGNORECASE,
)

GENERATION_KEY = "index_generation"
PUBLICATION_KEY = "publication_record"
PUBLICATION_PROTOCOL = 1


def graph_digest(symbol_rows: Iterable[Sequence], edge_rows: Iterable[Sequence]) -> str:
    """Canonical sha256 of a symbol graph (issue #8 R01).

    ONE function hashes both the graph about to be published and the rows
    read back from the stored tables, so "stored digest != recorded digest"
    reliably means somebody else rewrote the graph. Rows must already be in
    the canonical order: symbols by node_id, edges by (src, dst, kind).
    """
    digest = hashlib.sha256()
    _hash_rows(digest, symbol_rows)
    digest.update(b"--edges--\n")
    _hash_rows(digest, edge_rows)
    return digest.hexdigest()


_DIGEST_BATCH = 4096


def _hash_rows(digest, rows: Iterable[Sequence]) -> None:
    """Feed rows to ``digest`` as JSON, a fixed-size batch per encoder call.

    Batching by row COUNT keeps this deterministic for a given row sequence
    (both sides hash the same canonical order) while running the encoder
    once per batch instead of once per row, with bounded memory.
    """
    iterator = iter(rows)
    while True:
        batch = [tuple(row) for row in islice(iterator, _DIGEST_BATCH)]
        if not batch:
            return
        digest.update(json.dumps(batch, ensure_ascii=False, separators=(",", ":")).encode())
        digest.update(b"\n")


def canonical_graph_rows(
    symbols: Sequence[SymbolNode], edges: Sequence[Edge]
) -> tuple[list[tuple], list[tuple]]:
    """The rows ``add_symbols``/``add_edges`` will leave in the tables.

    Mirrors their ``INSERT OR IGNORE`` semantics (first node_id wins; edges
    are a set) and the stored column order, sorted canonically.
    """
    by_id: dict[str, tuple] = {}
    for s in symbols:
        by_id.setdefault(
            s.node_id,
            (
                s.node_id,
                s.symbol,
                s.kind.value,
                s.blob_hash,
                s.byte_start,
                s.byte_end,
                s.file_path,
                s.signature,
            ),
        )
    edge_rows = sorted({(e.src, e.dst, e.kind.value) for e in edges})
    return [by_id[k] for k in sorted(by_id)], edge_rows


def _batched(items: list, size: int = _SQLITE_MAX_VARS):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _pack_vector(vector: Sequence[float]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def _unpack_vector(blob: bytes, dim: int) -> list[float]:
    return list(struct.unpack(f"<{dim}f", blob))


class SQLiteIndexStore(IndexStore):
    """The concrete store. Everything else depends on the ABC, not this."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._tx_depth = 0
        self._snapshot_depth = 0
        self._connect()
        self._apply_schema()

    # ------------------------------------------------------------- lifecycle

    def _connect(self) -> None:
        # isolation_level=None: no implicit BEGIN/COMMIT, ever — transaction
        # boundaries are exactly the ones transaction()/read_snapshot() issue.
        self.conn = sqlite3.connect(self.db_path, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=10000")
        # Setting WAL on a database that is already WAL is harmless but may
        # need the write lock; ask first so opening a reader never writes.
        if self.conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._vec_enabled = self._try_load_sqlite_vec()
        self._tx_depth = 0
        self._snapshot_depth = 0

    def _reopen(self) -> None:
        """Discard a connection whose transaction state cannot be trusted."""
        try:
            self.conn.close()
        except sqlite3.Error:
            pass
        self._connect()

    def _try_load_sqlite_vec(self) -> bool:
        try:
            import sqlite_vec

            self.conn.enable_load_extension(True)
            sqlite_vec.load(self.conn)
            self.conn.enable_load_extension(False)
            return True
        except Exception:
            # Brute-force vector_search fallback keeps behavior correct
            # (slower on big repos). See CLAUDE.md §9 fallback ladder.
            return False

    def _schema_is_current(self, schema_sql: str) -> bool:
        """True when every object of schema.sql exists — checked read-only."""
        required = set(_SCHEMA_OBJECT_RE.findall(schema_sql))
        present = {
            row[0]
            for row in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
            )
        }
        if not required <= present:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM meta WHERE key = 'schema_version'"
        ).fetchone()
        return row is not None

    def _apply_schema(self) -> None:
        schema_sql = _SCHEMA_PATH.read_text(encoding="utf-8")
        if self._schema_is_current(schema_sql):
            return  # existing database: opening it performs no write
        # executescript() would implicitly COMMIT a transaction opened with a
        # separate execute(), so the BEGIN/COMMIT live inside the script.
        try:
            self.conn.executescript(
                "BEGIN IMMEDIATE;\n"
                + schema_sql
                + "\nINSERT OR IGNORE INTO meta(key, value) "
                f"VALUES('schema_version', '{SCHEMA_VERSION}');\nCOMMIT;"
            )
        except BaseException:
            self._rollback_quietly()
            raise

    # ----------------------------------------------------------- transactions

    def _rollback_quietly(self) -> None:
        try:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        """A write transaction; nests via savepoints (issue #8 F07).

        * Outermost: ``BEGIN IMMEDIATE`` ... ``COMMIT``; any exception (or a
          failing COMMIT) rolls the whole transaction back and re-raises.
        * Nested: ``SAVEPOINT``; an exception rolls back to the savepoint and
          re-raises, so a caller that catches it cannot commit partial inner
          work.
        * Refused inside a read snapshot: upgrading a pinned snapshot to a
          writer fails with SQLITE_BUSY_SNAPSHOT as soon as anyone else has
          published, so that is a programming error, reported up front.
        """
        if self._snapshot_depth:
            raise RuntimeError(
                "write transaction requested inside a read snapshot; "
                "finish the read (leave read_snapshot()) before writing"
            )
        if self._tx_depth == 0:
            self.conn.execute("BEGIN IMMEDIATE")
            self._tx_depth = 1
            try:
                yield
            except BaseException:
                self._tx_depth = 0
                self._rollback_quietly()
                raise
            self._tx_depth = 0
            try:
                self.conn.execute("COMMIT")
            except BaseException:
                self._rollback_quietly()
                raise
        else:
            name = f"sherpa_sp_{self._tx_depth}"
            self.conn.execute(f"SAVEPOINT {name}")
            self._tx_depth += 1
            try:
                yield
            except BaseException:
                self._tx_depth -= 1
                self.conn.execute(f"ROLLBACK TO {name}")
                self.conn.execute(f"RELEASE {name}")
                raise
            self._tx_depth -= 1
            self.conn.execute(f"RELEASE {name}")

    @property
    def in_transaction(self) -> bool:
        return self._tx_depth > 0

    @contextlib.contextmanager
    def read_snapshot(self) -> Iterator[None]:
        """One consistent published view for a whole read operation.

        WAL gives a read transaction a stable snapshot: every statement run
        inside sees the same publication, however many syncs commit
        meanwhile. Nested use (or use inside a write transaction) is a
        pass-through. The snapshot is pinned immediately — a deferred BEGIN
        alone does not fix it until the first read.
        """
        if self._tx_depth or self._snapshot_depth:
            nested_snapshot = bool(self._snapshot_depth)
            if nested_snapshot:
                self._snapshot_depth += 1
            try:
                yield
            finally:
                if nested_snapshot:
                    self._snapshot_depth -= 1
            return
        self.conn.execute("BEGIN")
        try:
            self.conn.execute("SELECT 1 FROM meta LIMIT 1").fetchone()
        except BaseException:
            self._rollback_quietly()
            raise
        self._snapshot_depth = 1
        try:
            yield
        finally:
            self._snapshot_depth = 0
            try:
                self.conn.execute("ROLLBACK")
            except sqlite3.Error:
                # never leak a transaction into the next operation
                self._reopen()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "SQLiteIndexStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------ blobs

    def add_blob(self, blob_hash: str, language: str, size_bytes: int) -> None:
        with self.transaction():
            self.conn.execute(
                """
                INSERT INTO blobs(blob_hash, language, size_bytes, active)
                VALUES(?, ?, ?, 1)
                ON CONFLICT(blob_hash) DO UPDATE SET active = 1
                """,
                (blob_hash, language, size_bytes),
            )

    def has_blob(self, blob_hash: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM blobs WHERE blob_hash = ?", (blob_hash,)
        ).fetchone()
        return row is not None

    def active_blobs(self) -> set[str]:
        rows = self.conn.execute("SELECT blob_hash FROM blobs WHERE active = 1")
        return {row[0] for row in rows}

    def set_blobs_active(self, blob_hashes: Iterable[str], active: bool) -> None:
        hashes = list(blob_hashes)
        with self.transaction():
            for batch in _batched(hashes):
                placeholders = ",".join("?" * len(batch))
                self.conn.execute(
                    f"UPDATE blobs SET active = ? WHERE blob_hash IN ({placeholders})",
                    [1 if active else 0, *batch],
                )

    # ------------------------------------------------------------------ files

    def map_files(self, ref: str, path_to_blob: dict[str, str]) -> None:
        with self.transaction():
            self.conn.execute("DELETE FROM files WHERE ref = ?", (ref,))
            self.conn.executemany(
                "INSERT INTO files(ref, path, blob_hash) VALUES(?, ?, ?)",
                [(ref, path, blob) for path, blob in path_to_blob.items()],
            )

    def files_for_ref(self, ref: str) -> dict[str, str]:
        rows = self.conn.execute(
            "SELECT path, blob_hash FROM files WHERE ref = ?", (ref,)
        )
        return {row[0]: row[1] for row in rows}

    # ----------------------------------------------------------------- chunks

    def add_chunks(self, chunks: Sequence[Chunk]) -> None:
        with self.transaction():
            for chunk in chunks:
                cur = self.conn.execute(
                    """
                    INSERT OR IGNORE INTO chunks
                        (chunk_id, blob_hash, byte_start, byte_end,
                         file_path, language, code, breadcrumb)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        chunk.chunk_id,
                        chunk.blob_hash,
                        chunk.byte_start,
                        chunk.byte_end,
                        chunk.file_path,
                        chunk.language,
                        chunk.code,
                        chunk.breadcrumb,
                    ),
                )
                if cur.rowcount:  # only brand-new chunks get an FTS row
                    self.conn.execute(
                        "INSERT INTO chunks_fts(chunk_id, breadcrumb, code) VALUES(?, ?, ?)",
                        (chunk.chunk_id, chunk.breadcrumb, chunk.code),
                    )

    def _row_to_chunk(self, row: sqlite3.Row) -> Chunk:
        return Chunk(
            blob_hash=row["blob_hash"],
            byte_start=row["byte_start"],
            byte_end=row["byte_end"],
            file_path=row["file_path"],
            language=row["language"],
            code=row["code"],
            breadcrumb=row["breadcrumb"],
        )

    def get_chunk(self, chunk_id: str) -> Optional[Chunk]:
        row = self.conn.execute(
            "SELECT * FROM chunks WHERE chunk_id = ?", (chunk_id,)
        ).fetchone()
        return self._row_to_chunk(row) if row else None

    def chunks_for_blob(self, blob_hash: str) -> list[Chunk]:
        rows = self.conn.execute(
            "SELECT * FROM chunks WHERE blob_hash = ? ORDER BY byte_start, byte_end",
            (blob_hash,),
        )
        return [self._row_to_chunk(row) for row in rows]

    # ---------------------------------------------------------------- symbols

    def add_symbols(self, symbols: Sequence[SymbolNode]) -> None:
        with self.transaction():
            self.conn.executemany(
                """
                INSERT OR IGNORE INTO symbols
                    (node_id, symbol, kind, blob_hash, byte_start, byte_end,
                     file_path, signature)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        s.node_id,
                        s.symbol,
                        s.kind.value,
                        s.blob_hash,
                        s.byte_start,
                        s.byte_end,
                        s.file_path,
                        s.signature,
                    )
                    for s in symbols
                ],
            )

    def add_edges(self, edges: Sequence[Edge]) -> None:
        with self.transaction():
            self.conn.executemany(
                "INSERT OR IGNORE INTO edges(src, dst, kind) VALUES(?, ?, ?)",
                [(e.src, e.dst, e.kind.value) for e in edges],
            )

    def _row_to_symbol(self, row: sqlite3.Row) -> SymbolNode:
        from codesherpa.contracts.types import SymbolKind

        return SymbolNode(
            symbol=row["symbol"],
            kind=SymbolKind(row["kind"]),
            blob_hash=row["blob_hash"],
            byte_start=row["byte_start"],
            byte_end=row["byte_end"],
            file_path=row["file_path"],
            signature=row["signature"],
        )

    def get_definitions(self, symbol: str) -> list[SymbolNode]:
        rows = self.conn.execute(
            """
            SELECT s.* FROM symbols s
            JOIN blobs b ON b.blob_hash = s.blob_hash AND b.active = 1
            WHERE s.symbol = ?
            ORDER BY s.file_path, s.byte_start
            """,
            (symbol,),
        )
        return [self._row_to_symbol(row) for row in rows]

    def get_edges(
        self,
        node_id: str,
        kind: Optional[EdgeKind] = None,
        incoming: bool = False,
    ) -> list[Edge]:
        column = "dst" if incoming else "src"
        sql = f"SELECT src, dst, kind FROM edges WHERE {column} = ?"
        params: list = [node_id]
        if kind is not None:
            sql += " AND kind = ?"
            params.append(kind.value)
        sql += " ORDER BY src, dst, kind"
        rows = self.conn.execute(sql, params)
        return [Edge(src=r["src"], dst=r["dst"], kind=EdgeKind(r["kind"])) for r in rows]

    # ------------------------------------------------------------- embeddings

    def get_embedding(self, chunk_id: str) -> Optional[list[float]]:
        row = self.conn.execute(
            "SELECT dim, vector FROM embeddings WHERE chunk_id = ?", (chunk_id,)
        ).fetchone()
        if row is None:
            return None
        return _unpack_vector(row["vector"], row["dim"])

    def _ensure_vec_table(self, dim: int) -> bool:
        """Create the vec0 KNN table on first use; returns availability."""
        if not self._vec_enabled:
            return False
        stored = self.get_meta("vec_dim")
        if stored is None:
            with self.transaction():
                self.conn.execute(
                    f"""
                    CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks USING vec0(
                        chunk_id TEXT PRIMARY KEY,
                        embedding float[{dim}] distance_metric=cosine
                    )
                    """
                )
                self.conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES('vec_dim', ?)",
                    (str(dim),),
                )
            return True
        if int(stored) != dim:
            raise ValueError(
                f"embedding dim {dim} != index dim {stored}; "
                "re-init the index to change embedding models"
            )
        return True

    def put_embedding(self, chunk_id: str, vector: Sequence[float], model: str) -> None:
        vector = list(vector)
        packed = _pack_vector(vector)
        use_vec = self._ensure_vec_table(len(vector))
        with self.transaction():
            self.conn.execute(
                """
                INSERT OR REPLACE INTO embeddings(chunk_id, model, dim, vector)
                VALUES (?, ?, ?, ?)
                """,
                (chunk_id, model, len(vector), packed),
            )
            if use_vec:
                self.conn.execute(
                    "DELETE FROM vec_chunks WHERE chunk_id = ?", (chunk_id,)
                )
                self.conn.execute(
                    "INSERT INTO vec_chunks(chunk_id, embedding) VALUES(?, ?)",
                    (chunk_id, packed),
                )

    # ---------------------------------------------------------------- queries

    def _active_chunk_ids(self, chunk_ids: Iterable[str]) -> set[str]:
        ids = list(chunk_ids)
        active: set[str] = set()
        for batch in _batched(ids):
            placeholders = ",".join("?" * len(batch))
            rows = self.conn.execute(
                f"""
                SELECT c.chunk_id FROM chunks c
                JOIN blobs b ON b.blob_hash = c.blob_hash AND b.active = 1
                WHERE c.chunk_id IN ({placeholders})
                """,
                batch,
            )
            active.update(row[0] for row in rows)
        return active

    def fts_search(self, query: str, limit: int = 100) -> list[tuple[str, float]]:
        tokens = _TOKEN_RE.findall(query)
        if not tokens:
            return []
        # Quote every token: user queries must never hit FTS5 syntax errors.
        match = " OR ".join(f'"{t}"' for t in tokens)
        rows = self.conn.execute(
            """
            SELECT f.chunk_id, bm25(chunks_fts) AS rank
            FROM chunks_fts f
            JOIN chunks c ON c.chunk_id = f.chunk_id
            JOIN blobs b ON b.blob_hash = c.blob_hash AND b.active = 1
            WHERE chunks_fts MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (match, limit),
        )
        # bm25() is smaller-is-better; negate so higher is better.
        return [(row[0], -row[1]) for row in rows]

    def vector_search(self, vector: Sequence[float], limit: int = 100) -> list[tuple[str, float]]:
        vector = list(vector)
        if self._vec_enabled and self.get_meta("vec_dim") is not None:
            return self._vector_search_vec0(vector, limit)
        return self._vector_search_bruteforce(vector, limit)

    def _vector_search_vec0(self, vector: list[float], limit: int) -> list[tuple[str, float]]:
        # Over-fetch, then restrict to active blobs (vec0 KNN can't join).
        k = limit * 4
        rows = self.conn.execute(
            """
            SELECT chunk_id, distance FROM vec_chunks
            WHERE embedding MATCH ? AND k = ?
            ORDER BY distance
            """,
            (_pack_vector(vector), k),
        ).fetchall()
        active = self._active_chunk_ids(row[0] for row in rows)
        results = [
            (row[0], 1.0 - row[1])  # cosine distance -> similarity
            for row in rows
            if row[0] in active
        ]
        return results[:limit]

    def _vector_search_bruteforce(self, vector: list[float], limit: int) -> list[tuple[str, float]]:
        rows = self.conn.execute(
            """
            SELECT e.chunk_id, e.dim, e.vector FROM embeddings e
            JOIN chunks c ON c.chunk_id = e.chunk_id
            JOIN blobs b ON b.blob_hash = c.blob_hash AND b.active = 1
            """
        ).fetchall()
        scored = []
        for row in rows:
            other = _unpack_vector(row["vector"], row["dim"])
            if len(other) != len(vector):
                continue
            score = sum(a * b for a, b in zip(vector, other))
            scored.append((row["chunk_id"], score))
        scored.sort(key=lambda item: (-item[1], item[0]))
        return scored[:limit]

    def symbol_search(self, name: str, limit: int = 20) -> list[SymbolNode]:
        needle = name.lower()
        if not needle:
            return []
        escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = self.conn.execute(
            r"""
            SELECT s.* FROM symbols s
            JOIN blobs b ON b.blob_hash = s.blob_hash AND b.active = 1
            WHERE LOWER(s.symbol) LIKE '%' || ? || '%' ESCAPE '\'
            """,
            (escaped,),
        ).fetchall()

        def score(row: sqlite3.Row) -> tuple:
            sym = row["symbol"].lower()
            return (
                0 if sym == needle else 1 if sym.startswith(needle) else 2,
                len(sym),
                row["symbol"],
                row["file_path"],
            )

        return [self._row_to_symbol(row) for row in sorted(rows, key=score)[:limit]]

    # ---------------------------------------------- staging (issue #8, D53)
    #
    # Non-contract, writer-side API used only by gitlayer.sync. Nothing here
    # is visible to readers until publish_staged() runs inside the publish
    # transaction.

    def known_blobs(self) -> set[str]:
        """Every blob hash present in ``blobs`` (active or not)."""
        return {row[0] for row in self.conn.execute("SELECT blob_hash FROM blobs")}

    def is_blob_active(self, blob_hash: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM blobs WHERE blob_hash = ? AND active = 1", (blob_hash,)
        ).fetchone()
        return row is not None

    def chunkless_blobs(self, blob_hashes: Iterable[str]) -> set[str]:
        """Known NON-EMPTY blobs among ``blob_hashes`` that have no chunks.

        Such a row can only come from an interrupted pre-#8 sync (blob
        committed, chunks never written). Empty blobs legitimately have none.
        """
        damaged: set[str] = set()
        for batch in _batched(list(blob_hashes)):
            placeholders = ",".join("?" * len(batch))
            rows = self.conn.execute(
                f"""
                SELECT b.blob_hash FROM blobs b
                WHERE b.blob_hash IN ({placeholders})
                  AND b.size_bytes > 0
                  AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.blob_hash = b.blob_hash)
                """,
                batch,
            )
            damaged.update(row[0] for row in rows)
        return damaged

    def staged_blobs(self) -> dict[str, tuple[str, int, str]]:
        """blob_hash -> (language, size_bytes, path) of everything staged."""
        rows = self.conn.execute(
            "SELECT blob_hash, language, size_bytes, path FROM staged_blobs"
        )
        return {row[0]: (row[1], row[2], row[3]) for row in rows}

    def stage_blob(
        self,
        blob_hash: str,
        language: str,
        size_bytes: int,
        path: str,
        chunks: Sequence[Chunk],
    ) -> None:
        """Stage one parsed blob (row + all its chunks) in ONE transaction."""
        with self.transaction():
            self.conn.execute("DELETE FROM staged_chunks WHERE blob_hash = ?", (blob_hash,))
            self.conn.execute(
                "INSERT OR REPLACE INTO staged_blobs(blob_hash, language, size_bytes, path) "
                "VALUES (?, ?, ?, ?)",
                (blob_hash, language, size_bytes, path),
            )
            self.conn.executemany(
                """
                INSERT OR REPLACE INTO staged_chunks
                    (chunk_id, blob_hash, byte_start, byte_end,
                     file_path, language, code, breadcrumb)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        c.chunk_id,
                        c.blob_hash,
                        c.byte_start,
                        c.byte_end,
                        c.file_path,
                        c.language,
                        c.code,
                        c.breadcrumb,
                    )
                    for c in chunks
                ],
            )

    def discard_staged(self, blob_hashes: Iterable[str]) -> None:
        hashes = list(blob_hashes)
        if not hashes:
            return
        with self.transaction():
            for batch in _batched(hashes):
                placeholders = ",".join("?" * len(batch))
                self.conn.execute(
                    f"DELETE FROM staged_chunks WHERE blob_hash IN ({placeholders})", batch
                )
                self.conn.execute(
                    f"DELETE FROM staged_blobs WHERE blob_hash IN ({placeholders})", batch
                )

    def publish_staged(self, blob_hashes: Iterable[str]) -> int:
        """Move staged blobs into blobs/chunks/chunks_fts; returns chunks moved.

        MUST run inside the publish transaction. New blobs arrive inactive
        (the caller's activation step flips them with everything else); an
        existing row — a chunkless legacy blob being repaired — keeps its
        activation and only gets its language/size refreshed. FTS rows are
        written for exactly the chunks that are new to ``chunks``, in a
        deterministic order.
        """
        if not self.in_transaction:
            raise RuntimeError("publish_staged() must run inside a transaction")
        moved = 0
        for batch in _batched(sorted(blob_hashes)):
            placeholders = ",".join("?" * len(batch))
            self.conn.execute(
                f"""
                INSERT INTO blobs(blob_hash, language, size_bytes, active)
                SELECT blob_hash, language, size_bytes, 0 FROM staged_blobs
                WHERE blob_hash IN ({placeholders})
                ON CONFLICT(blob_hash) DO UPDATE SET
                    language = excluded.language, size_bytes = excluded.size_bytes
                """,
                batch,
            )
            self.conn.execute(
                f"""
                INSERT INTO chunks_fts(chunk_id, breadcrumb, code)
                SELECT s.chunk_id, s.breadcrumb, s.code FROM staged_chunks s
                WHERE s.blob_hash IN ({placeholders})
                  AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.chunk_id = s.chunk_id)
                ORDER BY s.blob_hash, s.byte_start, s.byte_end
                """,
                batch,
            )
            cur = self.conn.execute(
                f"""
                INSERT OR IGNORE INTO chunks
                    (chunk_id, blob_hash, byte_start, byte_end,
                     file_path, language, code, breadcrumb)
                SELECT chunk_id, blob_hash, byte_start, byte_end,
                       file_path, language, code, breadcrumb
                FROM staged_chunks WHERE blob_hash IN ({placeholders})
                ORDER BY blob_hash, byte_start, byte_end
                """,
                batch,
            )
            moved += cur.rowcount
            self.conn.execute(
                f"DELETE FROM staged_chunks WHERE blob_hash IN ({placeholders})", batch
            )
            self.conn.execute(
                f"DELETE FROM staged_blobs WHERE blob_hash IN ({placeholders})", batch
            )
        return moved

    # ------------------------------------------- graph publication (issue #8)

    def replace_graph(self, symbols: Sequence[SymbolNode], edges: Sequence[Edge]) -> None:
        """Replace symbols + edges as one unit (never an empty-graph window)."""
        with self.transaction():
            self.conn.execute("DELETE FROM symbols")
            self.conn.execute("DELETE FROM edges")
            self.add_symbols(symbols)
            self.add_edges(edges)

    def stored_graph_digest(self) -> str:
        """:func:`graph_digest` of the symbols/edges tables as stored now."""
        symbol_rows = self.conn.execute(
            """
            SELECT node_id, symbol, kind, blob_hash, byte_start, byte_end,
                   file_path, signature
            FROM symbols ORDER BY node_id
            """
        )
        symbols_part = [tuple(row) for row in symbol_rows]
        edge_rows = self.conn.execute(
            "SELECT src, dst, kind FROM edges ORDER BY src, dst, kind"
        )
        return graph_digest(symbols_part, (tuple(row) for row in edge_rows))

    # ------------------------------------------- publication identity (R01)

    def generation(self) -> int:
        """The published generation; 0 before the first publication."""
        value = self.get_meta(GENERATION_KEY)
        try:
            return int(value) if value is not None else 0
        except ValueError:
            return 0

    def publication_record(self) -> Optional[dict]:
        raw = self.get_meta(PUBLICATION_KEY)
        if raw is None:
            return None
        try:
            record = json.loads(raw)
        except ValueError:
            return None
        return record if isinstance(record, dict) else None

    def write_publication(self, generation: int, head: str, graph_tag: str, digest: str) -> None:
        """Record what was just published; MUST run inside the publish txn."""
        if not self.in_transaction:
            raise RuntimeError("write_publication() must run inside a transaction")
        record = {
            "protocol": PUBLICATION_PROTOCOL,
            "generation": generation,
            "head": head,
            "graph_tag": graph_tag,
            "graph_digest": digest,
        }
        self.set_meta(GENERATION_KEY, str(generation))
        self.set_meta(PUBLICATION_KEY, json.dumps(record, sort_keys=True))

    # ---------------------------------------------------- status (issue #8)

    def index_counts(self) -> dict[str, dict[str, int]]:
        """Published-view counts vs cache diagnostics, kept strictly apart.

        ``published`` is what readers can reach (active blobs and what hangs
        off them); ``cache`` is everything retained for cheap branch switches
        plus whatever an in-flight or crashed sync has staged.
        """

        def one(sql: str) -> int:
            return int(self.conn.execute(sql).fetchone()[0])

        published = {
            "files": one("SELECT COUNT(*) FROM files WHERE ref = 'HEAD'"),
            "blobs": one("SELECT COUNT(*) FROM blobs WHERE active = 1"),
            "chunks": one(
                "SELECT COUNT(*) FROM chunks c "
                "JOIN blobs b ON b.blob_hash = c.blob_hash AND b.active = 1"
            ),
            "symbols": one("SELECT COUNT(*) FROM symbols"),
            "edges": one("SELECT COUNT(*) FROM edges"),
            "embeddings": one(
                "SELECT COUNT(*) FROM embeddings e "
                "JOIN chunks c ON c.chunk_id = e.chunk_id "
                "JOIN blobs b ON b.blob_hash = c.blob_hash AND b.active = 1"
            ),
        }
        cache = {
            "blobs": one("SELECT COUNT(*) FROM blobs"),
            "chunks": one("SELECT COUNT(*) FROM chunks"),
            "embeddings": one("SELECT COUNT(*) FROM embeddings"),
            "staged_blobs": one("SELECT COUNT(*) FROM staged_blobs"),
            "staged_chunks": one("SELECT COUNT(*) FROM staged_chunks"),
        }
        return {"published": published, "cache": cache}

    # ------------------------------------------------------------------- meta

    def get_meta(self, key: str) -> Optional[str]:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)
        ).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self.transaction():
            self.conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                (key, value),
            )
