# Decisions

Non-obvious choices, with reasoning. Append-only; newest last.

## D1 — Fixture ships as a build script, not a tarball (Phase 0)
CLAUDE.md §10 allows either. A script (`tests/fixtures/build_miniproject.py`)
keeps the fixture reviewable in diffs, avoids a binary blob in git, and is
deterministic (fixed author/committer identity + timestamps + `HOME` pinned
during git calls → identical commit SHAs on every build; asserted by
`test_build_is_deterministic`). Tests build it on demand into the gitignored
`tests/fixtures/miniproject/`.

## D2 — Runtime dependencies declared per phase, not up front (Phase 0)
`pyproject.toml` starts with zero runtime deps even though §6 approves pygit2,
tree-sitter, sentence-transformers, etc. Reason: the Verifier does a fresh
`pip install -e .` every phase; pulling torch/sentence-transformers before
Phase 3 needs them would add gigabytes and minutes to every verification run
for no benefit. Each phase adds only the approved deps it actually uses. This
is not a §2.6 event — everything added later must still come from the §6 list
(anything else still requires a DECISIONS entry).

## D3 — Dev machine Python is 3.9; project uses uv-managed CPython 3.12 (Phase 0)
The spec requires Python ≥3.11 and this Mac ships only 3.9.6. Installed `uv`
(via Homebrew) and `uv python install 3.12`; the project venv is created with
`uv venv --python 3.12 .venv`. No effect on the package itself
(`requires-python = ">=3.11"`).

## D4 — Enum kinds are `str`/`int` subclasses; IDs are colon-joined strings (Phase 0)
`SymbolKind`/`EdgeKind`/`RetrievalSource` subclass `str` so they serialize
directly into SQLite/JSON without adapters. `Chunk.chunk_id` =
`blob_hash:byte_start:byte_end` and `SymbolNode.node_id` adds `:symbol` —
deterministic, human-debuggable primary keys that encode the content-addressed
design (same blob → same ids), which the Golden Test relies on.

## D5 — test_cli unimplemented-command probe retargeted `status` → `search` (Phase 1)
Phase 0's `test_unimplemented_subcommand_exits_nonzero` used `status` as its
probe. Phase 1 is *specified* (§10) to implement `status`, so the probe's
example became wrong while its intent ("unimplemented subcommands exit 2 with
a clear message") stayed valid. Retargeted to `search` (unimplemented until
Phase 3). Not a weakening: the assertion set is unchanged, only the probe
command moved. Recorded per §2.1.

## D6 — Binary blobs are sniffed but never stored (Phase 1)
`sync` skips blobs whose first 8 KiB contain NUL. They get no `blobs` row, so
they are re-sniffed on later syncs. Alternative (storing them as
`language='binary'`, inactive) would avoid the re-read but put never-indexed
content in the store and complicate the active-set logic. Binaries are rare in
source repos and a libgit2 blob read is cheap; correctness/simplicity wins.

## D7 — Phase 1 tracks exactly one ref: HEAD (Phase 1)
§7.1 allows "any indexed ref". Hooks fire on every history-changing operation
(post-commit/checkout/merge/rewrite), so tracking the current HEAD keeps the
index exactly as fresh as the working checkout, and the golden test's
incremental==rebuild equality is well-defined. Multi-ref tracking (e.g. all
local branches) is a straightforward extension of `files(ref,...)` later.

## D8 — vector_search: sqlite-vec vec0 with a pure-Python brute-force fallback (Phase 1)
The vec0 virtual table needs its dimension fixed at CREATE time, but the
embedding model (hence dim) is chosen in Phase 3 — so the table is created
lazily on first `put_embedding` and the dim pinned in `meta.vec_dim`. If the
sqlite extension cannot load on some interpreter, `vector_search` falls back
to a brute-force dot-product scan over the `embeddings` table: identical
results, slower on big repos (fallback per §9; acceptable because correctness
is unaffected and Phase 3 measures latency).

## D9 — Indexing skips >2 MiB files (Phase 1)
§7.1 requires skipping generated code. Size is the cheapest reliable proxy for
"generated" that works before reading the blob (5 MB bundled JS attack in the
verifier's playbook). 2 MiB is far above any hand-written source file.
Configurable later if a real repo proves otherwise.

## D10 — tree-sitter-language-pack ≥1.12: use get_language(), not get_parser() (Phase 2)
`tslp.get_parser()` now returns a Rust-backed parser with a different API
(`parse(str)`, `root_node` as a method). Only
`tree_sitter.Parser(tslp.get_language(name))` yields the documented Python
API (bytes in, `Node.start_byte/end_byte/children/child_by_field_name`).
Verified by introspection against installed tree-sitter 0.26.0 /
language-pack 1.12.2. Deps added per §6: tree-sitter,
tree-sitter-language-pack.

## D11 — cAST merge is one flat greedy pass over the piece sequence (Phase 2)
After recursive splitting, pieces are merged left-to-right while the combined
non-whitespace size stays ≤ max_chunk (sizes are additive across contiguous
extents, so merging is O(n)). Merging deliberately crosses recursion
boundaries: when a class is split, its tiny header tokens (`class Foo:`) must
merge with the first method pieces or they would become absurd standalone
chunks. Consequence: a small trailing method may share a chunk with the next
top-level sibling — acceptable per §7.2's "greedily merge adjacent small
sibling chunks" and byte-exactness is preserved either way.

## D12 — Python docstrings may be bare `string` nodes (Phase 2)
The bundled tree-sitter-python grammar yields a def/class docstring as a bare
`string` first child of `block` (not wrapped in `expression_statement` as in
some grammar versions). Breadcrumb extraction handles both shapes.

## D13 — cAST recursion guard: depth cap 50 + fallback safety net (Phase 2, verifier finding)
Phase 2 verifier FAIL finding 2: chained-operator expressions (generated JS,
`1+1+...`) nest one AST level per operator, so `_split` could exceed Python's
stack on syntactically valid files that pass every skip rule. Fix: (a) beyond
50 split levels the chunker degrades to the iterative line-boundary hard
split — real code structure is exhausted far shallower, so chunk quality is
unaffected; (b) the whole split/merge/breadcrumb pipeline is wrapped so ANY
unexpected error logs a warning and falls back to line windows (§7.2 "never
crash the indexer"). Regression tests: deeply nested JS + Python inputs.
Finding 1 (tree-sitter deps missing from pyproject.toml) fixed in the same
commit; finding 3 (no direct JS test) addressed with a JS class/breadcrumb test.

## D14 — Golden-test hardening between Phases 2 and 3 (no phase boundary)
Four changes on core-index-owned files, prompted by review:
(a) `op_merge_change`: merges previously used only `-s ours` (tree never
moved); the new op commits a fresh file on a side branch and merges it back
with the default strategy + `--no-ff`, so the post-merge/git-pull scenario
(merge introduces new blobs) is genuinely covered. Ops abort cleanly on
unexpected conflict to stay total.
(b) `GOLDEN_DEEP=1` env gate: derandomize off, max_examples 25 — a
randomized soak that must pass once before the Phase 5 merge (documented in
the module docstring). Default run unchanged (fast, derandomized, <120 s).
(c) Fixture v2: `webclient/scripts/export_tasks.js` (class TaskExporter +
exported formatTaskRow, verified to load under node) added as commit 7 of the
build script — closes the Phase 2 verifier's "no plain .js in fixture" note.
Earlier commit SHAs are unchanged (append-only history). A version marker in
the built repo's `.git/` (`FIXTURE_VERSION`) makes conftest rebuild stale
prebuilt fixtures; conftest.py edited under fixtures-infrastructure ownership.
(d) `golden_state()` refactored to a declarative `GOLDEN_PROJECTION` extractor
map. Phases 3 and 4 MUST extend it (embeddings; symbols+edges) and hold an
explicit ownership exception to edit that map/their extractors only.

## D15 — graph/ reads git via subprocess plumbing, not pygit2 (Phase 4)
`graph/gitio.py` uses `git ls-tree` / `cat-file --batch` / `log` for the
read-only needs of extraction, recency ranking, and `get_recent_changes`.
Reasons: (a) gitlayer/ (the pygit2 owner, §8) belongs to core-index and had
not merged when graph-mcp was built; (b) these are four tiny read paths.
This is the §9 fallback (pygit2 → subprocess git): `TODO(upgrade)` marker in
gitio.py — route through gitlayer after merge. (Numbered D5 in the graph-mcp
worktree before rebase; renumbered when core-index's D5–D14 merged first.)

## D16 — Call/reference resolution: language-family fence + generic-name stoplist (Phase 4)
Best-effort resolution (§7.3: same file → same package → imports; no type
inference) produced two systematic false-edge classes on the fixture:
(1) cross-language hits (`urllib.request` in Python resolving to the unique
TS `request()`), fixed by only resolving across files within a language
family (python | ecma); (2) receiver-blind builtin method names
(`payload.get(...)` resolving to `MemoCache.get`), fixed by a stoplist of
~60 dict/list/str/Array/Promise/console method names that never resolve
beyond a same-file definition or an explicit import. Cost: one true edge on
the fixture (`_user_cache.get` → `MemoCache.get`); gain: every observed
false edge. Precision wins for ranked get_callers output.

## D17 — Eval factory contract and gate shape (Phase 4 builds the harness, Phase 3 runs it)
`eval/run_eval.py` gates on a retriever factory `(repo_path, mode) ->
Retriever` with mode ∈ {hybrid, bm25, vector}; default dotted path
`codesherpa.retrieve:build_eval_retriever` (Phase 3 must provide it — proposed
in PROGRESS.md). Thresholds are module constants (0.80/0.60, §13) with no
CLI override, so they cannot be lowered without a diff in this file. Hit
definition: a top-5 result whose `chunk.file_path` is in the gold entry's
`expected_files`.

## D18 — MCP search_code budget bounds the whole response (Phase 4)
`PackedContext.total_tokens ≤ budget` bounds chunk content, but the JSON
envelope (breadcrumbs, expand_ids, rationale) added ~40 % on top, breaching
the "<4000 tokens default" criterion. The server now trims trailing results
until the *serialized response* fits the budget and reports `truncated: n`.
Token frugality is the product; the envelope is not free.

## D19 — Graph tables are recomputed and replaced on every sync (Phase 4)
Symbols/edges are a *global* function of the active path→blob mapping:
adding one file can re-resolve an unchanged file's calls (same-package and
family-unique rules), and module names/packages derive from paths. Appending
rows per new blob therefore cannot keep incremental == rebuild — proven by
`test_new_file_rebinds_existing_callers`. So `graph/index.py::sync_graph`
(called at the end of every `gitlayer.sync`) re-extracts the active set and
REPLACES the two graph tables; the Golden Test's new `symbols`/`edges`
projections compare the whole tables and hold by construction (GOLDEN_DEEP
soak 25/25 green). Cost: one tree-sitter reparse of the active set per sync
(~150k LOC/s per Phase 2 numbers) while chunks/embeddings — the expensive
per-blob work — stay incremental, preserving the §4 insight.
`TODO(upgrade)` in graph/index.py: persist per-blob extraction facts so only
cross-file resolution reruns. The two `DELETE` statements use `store.conn`
directly: the write side of the indexing pipeline is already concrete-bound
(gitlayer constructs SQLiteIndexStore; map_files uses DELETE internally);
every query path (SymbolGraph/MCP/retrieval) remains ABC-only per the
contract. Also closes pre-merge verifier advisory A1: sync's skip rules
(>2 MiB, vendored, binary — D9) now shield graph extraction by construction.

## D20 — MCP tests consolidated onto the real stdio transport (Phase 4)
The pre-merge suite had 11 per-tool tests over the SDK's in-memory session.
Integration now demands the real transport, so the per-tool tests were
folded — assertions intact — into one stdio session test
(`test_stdio_server_every_tool_end_to_end`, subprocess server over the real
SQLite index) exercising every §7.6 tool; only edge cases (bad ref, tiny
budget, unknown expand_id, router path) stay on the in-memory session for
speed. Test COUNT went down; assertion coverage went up (real transport,
real store). Not a §2.1 weakening: nothing tested before is untested now.

## D21 — Gold set gains nl_hard and decoy query types (Phase 4)
`nl_hard` (8): wording shares zero identifier subtokens with the target
file — enforced forever by
`test_nl_hard_queries_share_no_identifier_tokens_with_targets`. `decoy` (2):
words lexically match a WRONG file (verified: term-count FTS ranks users.py
/ store.ts first). Baseline stand-in retriever scores 0.12 recall@5 on
nl_hard — these queries measure exactly what embeddings must add in Phase 3.
`VALID_TYPES` in test_gold_queries.py was extended (not relaxed): the
type-mix test now REQUIRES all five styles, and the minimum entry count rose
20 → 35. Additive eval-strengthening per §13.

## D22 — Token estimation is a dependency-free heuristic (Phase 3)
No tokenizer is on the §6 approved list, so the budget packer estimates
`ceil(len/4) + newlines/4` tokens (code averages ~3.5–4 chars/token on common
BPE vocabularies). The estimate deliberately errs high: the §7.5.6 "never
exceed budget" guarantee must hold for real tokenizers too. `TODO(upgrade)`:
swap in exact counting if a tokenizer dep is ever approved.

## D23 — Packer selects by density, returns by score (Phase 3)
§7.5.6 packs "greedy by score/token_count". Selection follows that literally,
but *presentation* order is score-descending: with density ordering, tiny
module-header chunks outranked the actual answers and cost 4 NL gold queries
(hybrid recall@5 0.84 → 0.92 after the change, MiniLM/no-rerank config).
The `PackedContext` contract only requires "descending usefulness".

## D24 — Eval relevance is symbol-aware, not file-level (Phase 3)
A result counts as relevant iff it comes from an expected file AND mentions an
expected symbol (breadcrumb or code). File-level relevance saturates on the
fixture — vector-only alone hits recall@5 = 1.00, which would make the §13
"hybrid strictly beats single methods" comparison meaningless — and file-level
credit for e.g. an unrelated chunk of `tasks.py` does not measure what
sherpa is for (returning the right *function*). Measured under file-level
relevance for the record (MiniLM, no rerank): vector-only 1.00/0.953, hybrid
0.92/0.907. Symbol-aware: vector-only 0.92/0.831, hybrid 0.92/0.888.

## D25 — Embedding model: nomic-embed-text-v1.5 (Phase 3 benchmark)
Fixture gold set, symbol-aware relevance, vector-only channel (isolates the
embedder), 93 chunks:

| model | vec recall@5 | vec MRR | embed time | note |
|---|---|---|---|---|
| nomic-ai/nomic-embed-text-v1.5 | 1.00 | 0.867 | 38.7 s | winner |
| jinaai/jina-embeddings-v2-base-code | 1.00 | 0.890 | 51.6 s | disqualified: remote code incompatible with transformers ≥5 (`find_pruneable_heads_and_indices` removed); only loads in a pinned transformers<5 venv, which our runtime can't ship |
| sentence-transformers/all-MiniLM-L6-v2 | 0.92 | 0.831 | 5.3 s | fallback baseline |

jina scored marginally higher MRR but cannot load under the modern stack —
running it required a throwaway venv with `transformers<5` + `sentence-
transformers<4`. nomic needs `trust_remote_code=True` + `einops` (added as a
runtime dep — §2.6 justification: required at model load by the chosen §6
model). Query/document prefixes (`search_query:`/`search_document:`) applied
per nomic's model card.

## D26 — Reranker: ms-marco-MiniLM-L-6-v2 (§9 fallback taken); rerank depth 30 (Phase 3)
CE forward passes dominate warm query latency on CPU. Fused-top-50 at
1200-char passages measured p95 ≈ 750 ms vs the §13 gate < 500 ms; depth 30 +
1000-char cap gives p95 = 444 ms with *identical* gold-set quality
(recall@5 1.00, MRR 0.873) — quality is preserved because the fused top-30
already contains every gold answer on this set. §7.5's "top 50" yields to the
§13 latency threshold per §15 priority order; `rerank_top` stays configurable.
BAAI/bge-reranker-v2-m3 (§6 primary, 568M params) benchmarked for the record —
see EVAL_LOG.md — and rejected for CPU latency; `TODO(upgrade)`: revisit on
GPU/quantized runtimes. Also: CE scores pass through a sigmoid so packing sees
positive scores; expansion discounts compose multiplicatively.

## D27 — Rerank stage redesigned for robustness on vocabulary-mismatch queries (Phase 3 integration)
Integrating the real store + hardened gold set exposed three defects in the
naive "CE rescores the fused top-N" design, each fixed and unit-tested:
(a) **Candidate pool = union of channel heads**, not fused-top-N. BM25
stopword floods pushed a vector-rank-4 chunk (q26, auth.ts) to fused rank 26
— beyond any reasonable rerank window, so the CE never saw it. The pool now
takes the head of each channel (8 vector, 8 BM25, 4 symbol) then fills from
fused order up to `rerank_top`.
(b) **Query-focused CE passages** (retrieve/passages.py). cAST chunks are
frequently whole files; head-truncation at the CE char cap hid definitions
deeper in the file. Passages are now the code window with maximal distinct
query-term coverage (identifier-split, deterministic, head-tiebreak).
Also cut p95 370 -> 184 ms (shorter average sequences).
(c) **CE order is rank-fused with the vector order** (weighted RRF, CE=1,
vector=`rerank_blend_vector_weight`), not a score overwrite. ms-marco-MiniLM
is web-trained and demotes correct code chunks on paraphrase queries where
the embedder is strong; conversely it rescues q32 (its rank 1 vs vector rank
6). Weight grid on the hardened set (internal symbol-aware relevance):

| w_vec | 1.0 | 1.5 | 2.0 | 2.5 | 3.0 | **4.0** | 6.0 |
|---|---|---|---|---|---|---|---|
| recall@5 | .914 | .914 | .914 | .914 | .943 | **.971** | .971 |
| MRR | .858 | .859 | .864 | .862 | .844 | **.844** | .845 |

w=4 chosen (start of the recall plateau; CE keeps lift power). Pure-CE mode
remains via `rerank_blend_vector=False`. Rerank depth is 20 with 700-char
passages (D26 latency reasoning; depth 30 measured p95 519 ms on real
whole-file chunks vs the <500 ms gate; depth 20 measures ~180 ms).
Official gate (eval/run_eval.py, file-level hits): hybrid 0.971/0.877
vs bm25 0.771 and vector 0.829 — GATE: PASS, sole miss q28.

## D28 — Embedding model benchmark re-run on REAL cAST chunks + hardened gold set (Phase 3 integration)
Real pipeline (gitlayer sync -> cAST whole-file-ish chunks with real
breadcrumbs), 34 chunks, 35 gold queries, vector-only channel, symbol-aware
relevance:

| model | vec recall@5 | vec MRR | embed 34 chunks | note |
|---|---|---|---|---|
| nomic-ai/nomic-embed-text-v1.5 | 0.94 | 0.830 | 13.6 s | **winner** (only §6 candidate that runs on our stack) |
| jinaai/jina-embeddings-v2-base-code | 0.97 | 0.847 | 11.8 s | still disqualified: loads only under transformers<5 (D25) |
| sentence-transformers/all-MiniLM-L6-v2 | 0.94 | 0.845 | 5.0 s | §9 fallback; parity with nomic on this fixture |

The §7.4 choice is between the two §6 candidates; jina remains runtime-
disqualified, so nomic stands. Observation for users/Phase 5: MiniLM reaches
parity on this small fixture at 7x the speed with no trust_remote_code —
worth re-benchmarking on real external repos before ship (`embed_model` is
config). The full pipeline passes the official gate with nomic (D27).

## D29 — Verifier findings: runtime deps restored; expired serve probe replaced (Phase 3, verifier FAIL round)
Final-verification FAIL had two mechanical causes, both fixed:
(a) **`sentence-transformers` + `einops` were missing from pyproject.toml.**
They were present on this branch pre-rebase; the third rebase's conflict
resolution script string-matched against main's OLD dependency-list text and
silently no-opped, dropping both lines while the comment referencing einops
survived. Clean installs then failed the eval gates and `sherpa serve`
died with a raw ModuleNotFoundError. Both are §6-sanctioned (D25 recorded
the einops justification); now actually declared. Lesson recorded: verify
conflict-resolution string replacements actually matched.
(b) **`test_serve_reports_missing_retrieval_pipeline` retired** (§2.1, D5
precedent). Its premise — "the retrieval pipeline does not exist yet, serve
must explain that and exit 2" — expired the moment this branch provided
`codesherpa.retrieve.build_retriever`; at commit 150a801 `serve .` genuinely
serves, so the probe failed in every configuration (and, per the verifier's
advisory, a passing real-serve run would have embedded the host repo from
inside the test suite: ~10 MB index + minutes of CPU). Replaced by
`test_serve_refuses_non_repository`: same fail-loudly/never-serve-fake-data
intent, asserted against the nearest remaining bad input (non-git dir,
nonzero exit, no .sherpa created), no server launch, no repo mutation.
Real serving is covered by the MCP stdio integration test. EVAL_LOG's
"273 passed at this commit" line was also stale (the suite run predated the
`build_retriever` commit); corrected in place with a note.

## D30 — Embedding computation moved out of server startup into init/sync (Phase 5)
Observed in the Phase 4 human smoke: `build_retriever` synced AND embedded the
whole repo before the MCP handshake, so a first `search_code` stalled ~1.5 min
(lazy model load) and a cold init embedded for ~2.5 min in silence. New
ownership: `sherpa init`/`sherpa sync` run the embedding pass
(codesherpa/retrieve/warm.py, with progress output — \r on a TTY, 10 % lines
otherwise); the production `build_retriever` only OPENS the existing index
(no sync, no embed, no model import) and raises `IndexNotBuiltError` when
there is none, so `sherpa serve` exits 2 with "run `sherpa init`"
instead of building an index as a side effect. While embeddings are missing
the server still serves (BM25 + symbol + router channels) and every
`search_code`/`index_status` response carries a `warming` field with the
missing-embedding count and a "run `sherpa sync`" hint — the amendment's
"warming status" option, chosen over in-server async embedding to keep the
serving process single-writer (the store connection is not thread-safe and
embedding contends for the same SQLite file the server reads).
Related choices:
(a) quiet syncs (= git hooks) embed incrementally but pass
`require_cached_model=True`: a hook never downloads a model; first downloads
belong to a foreground init/sync. Hook cost when models are cached: one model
load (~2–8 s) only when new chunks actually exist, else zero.
(b) Embeddings are invalidated by an `embed_tag` = model name + text version
recorded in `meta`: switching `embed_model` (or bumping EMBED_TEXT_VERSION)
wipes the old vectors and the vec0 dim pin instead of silently mixing vector
spaces in one KNN table (previously a dim mismatch raised at put time; a
same-dim model switch would have gone completely undetected).
(c) `sentence_transformers` loads pass `local_files_only=True` whenever the
model directory already has a snapshot in ~/.cache/sherpa/models (checked
against installed ST 5.6.0 signatures): warm starts perform zero network
calls (§3f).
(d) `sherpa search` implemented (it needs exactly this read-only wiring;
required for Phase 5 external-repo transcripts); the CLI
unimplemented-command probe retargeted `search` → `bench` per the D5
precedent — assertions unchanged.

## D31 — Router token regex stays ASCII-only (Phase 5 §3d decision)
`_TOKEN_RE = [A-Za-z_][A-Za-z0-9_]{2,}` deliberately does not use `\w`.
Reasons: (1) the router is a *precision* device — it bypasses dense retrieval
entirely, so a false identifier match costs an entire query's quality, while
a miss only costs the <50 ms fast path (the query still gets full hybrid
retrieval, including FTS5, which handles non-ASCII text fine); (2) the §7.2
target languages (Py/TS/JS/TSX) overwhelmingly use ASCII identifiers in
public code, and the symbol table lookup is exact-match, so widening only
helps repos with non-ASCII *definitions* — rare enough that we have no
corpus to validate against; (3) `\w` in Python matches digits/marks across
every script, which would promote ordinary words of non-English prose
queries to identifier candidates and re-open the "connect" hijack class D21
guarded against, now in scripts where the `_looks_like_identifier`
morphology heuristics (camelCase, snake_case) do not apply. Revisit on a
real user report with a concrete repo; the change would be a one-line regex
widening plus morphology rules per script. Exploratory check: emoji/CJK
identifiers index and retrieve via FTS/vector paths without crashing (Phase
2 verifier attack + this phase's external-repo runs).

## D32 — q28 fix attempt: docstring-weighted embedding text REJECTED (Phase 5 §3c)
q28 ("avoid asking the backend twice for the same person's details" →
pyserver/cache.py MemoCache) is the sole official-gate miss. Two variants
measured against the current text (breadcrumb + code), nomic, vector-only
ranking over the fixture's 34 real chunks, 35 gold queries:

| variant | recall@5 | MRR@5 | q28 rank | side effects |
|---|---|---|---|---|
| A current (ship) | 0.943 | 0.824 | 17 | — |
| B doc lines prepended to text | 0.943 | 0.795 | 17 | q32 rank 5→9 |
| C dual vectors (full + breadcrumb/doc summary), max-pool | 0.914 | 0.836 | 6 | q26→6, q32→8: net recall DOWN |

Diagnosis: the chunk's breadcrumb already contains the module docstring line
("Tiny in-memory TTL cache used for hot lookups (e.g. users by id)"), and a
doc-only summary vector still scores 0.572 vs the winner's 0.597 on q28 —
the miss is an embedder-semantics ceiling ("asking twice" ↛ "TTL cache"),
not a text-shaping problem, and every reshaping that helps q28 pushes other
nl_hard queries out of their top-5. Kept EMBED_TEXT_VERSION=1 / the D25 text
unchanged; q28 stays the documented honest limitation (README, EVAL_LOG).
Infrastructure kept from the attempt: the embed-tag invalidation (D30b)
makes any future text-version change safe to ship.

## D33 — Embedding model re-benchmark on real external repos: nomic stays default (Phase 5 §3a)
Fixture parity (D28) demanded a real-repo rematch. eval/external/bench_external.py
on flask (616 chunks, 14 gold queries) and sizly (216 chunks, 12 queries),
file-level hits, CPU:

| repo | model | vector-only r@5 / MRR | **hybrid r@5 / MRR** | embed time |
|---|---|---|---|---|
| flask | nomic-embed-text-v1.5 | 0.357 / 0.310 | **0.857 / 0.768** | 237.7 s |
| flask | all-MiniLM-L6-v2 | 0.786 / 0.583 | 0.786 / 0.649 | 6.4 s |
| sizly | nomic-embed-text-v1.5 | 0.417 / 0.361 | **0.833 / 0.674** | 75.4 s |
| sizly | all-MiniLM-L6-v2 | 0.833 / 0.688 | 0.833 / 0.632 | 1.7 s |

Two honest surprises: (1) nomic's ISOLATED vector channel is far weaker than
MiniLM's on real repos (0.36–0.42 vs 0.79–0.83) — the opposite of the
fixture ranking (D25/D28); (2) the FULL pipeline still ranks nomic first on
both repos (flask +0.071 recall / +0.119 MRR; sizly tie recall, +0.042 MRR):
the D27 channel-union + CE/vector rank blend compensates for weak isolated
dense rankings, and nomic's vectors still contribute more useful *candidates*
to the union than they lose in ordering. Decision: **ship nomic as default**
(§15 priority: retrieval quality over install friction) — the user-visible
metric is the hybrid, and it is strictly better or equal everywhere measured.
MiniLM stays one config line away (`embed_model`; embed-tag invalidation D30b
makes switching safe) for CPU-frugal users: 30–40× faster embedding at
0–7 pts hybrid recall cost. Recorded verbatim even though it complicates the
D25 story — the fixture benchmark overstated nomic's dense-channel edge.

## D34 — Graph expansion stays ON: flask/sizly delta measured (Phase 5 §3b)
The fixture delta (0.000) was uninformative. External measurement (same runs
as D33, shipping pipeline): recall@5 delta 0.000 on BOTH repos (flask
0.857→0.857, sizly 0.833→0.833); MRR: flask 0.821 (OFF) → 0.768 (ON)
= −0.054, sizly 0.660 (OFF) → 0.674 (ON) = +0.014. The §13 gate binds
recall (non-decreasing ✓). Mechanism of the flask MRR dip: expansion
attaches discounted (×0.6) neighbors of top hits, which can outrank a
lower-scored relevant chunk inside the top-5 without evicting it. Kept ON:
recall is gate-protected, the MRR effect is small and sign-mixed, and
expansion is the feature that surfaces callers/callees context agents
actually use (Phase 4 smoke). Config flag remains for A/B.

## D35 — A/B benchmark: execution choices and the target-miss handling (Phase 5)
Choices made before any run: model `sonnet` in both arms (identical-settings
rule; sized like real agent deployments); max-turns 40 + 20-min wall cap
(the cap converts a runaway session into an honest unsolved row — arm A hit
it once, 107 tool calls without an answer); `tokens_total` counts all input
variants incl. cache reads plus output (the CLI's cumulative session usage —
the harness's "input + output"), with fresh-token and billing-cost columns
reported alongside so no framing hides the raw number. Grading: programmatic
key-symbol/path match over the final answer, manual review of every row, and
one pre-declared judgment call applied symmetrically (an "…my earlier answer
stands" final message counts iff the key was stated earlier in-session;
happened once per arm). Ground-truth stripping is code, not discipline:
parse_tasks() removes HTML comments and was asserted against the leak
keywords before arm A ran.
Result: the §13 ≥50 % token-reduction target was missed (fixture −69.8 %,
sizly +2.2 %) while the solve-rate guardrail passed with B strictly better
(21/21 vs 19/21). Handling per the governing texts: numbers recorded
verbatim in EVAL_LOG (§10 Phase 5 "record honestly whatever the numbers
are"), the gap filed as BLOCKED.md B3 (§13), zero post-measurement reruns
or tuning (ab_harness honesty rules), and the phase proceeded to merge under
the human's explicit Phase 5 amendment "Record whatever the numbers are — no
cherry-picking" — read as pre-authorizing honest-miss-and-continue rather
than halting the mandated Phase 5+6 execution. The README's benchmark
section reports the miss in plain language and claims only what held up:
higher solve rate, fewer tool calls/file reads, cost parity.

## D36 — recent_changes: bare ISO dates pinned to UTC midnight (Phase 5)
The pre-merge full-suite run failed `test_since_iso_date` at 19:53 IST after
passing all day: git's approxidate reads a bare `--since=2024-01-07` as that
date at the CURRENT wall-clock time, so `get_recent_changes("2024-01-07")`
silently excluded same-day commits depending on when/where it ran — a
correctness bug in the code (its contract says "commits on or after the
date"), not in the test (§2.1: code fixed, test untouched). Bare dates are
now normalized to `<date>T00:00:00Z`; full ISO datetimes pass through
verbatim. UTC (not local) midnight so the same query returns the same
commits on every machine.

## D37 — Project renamed repograph → sherpa/codesherpa (human instruction, post-Phase-5)
Explicit human instruction (two messages, the second amending the first).
Final naming split and why: **PyPI distribution `codesherpa`**
(PyPI-unique) and **Python package/imports `codesherpa`** (the existing
PyPI `sherpa` package owns the `import sherpa` namespace — a top-level
module collision is unacceptable), while everything user-facing is
**`sherpa`**: console script / CLI command, MCP server name, index dir
`.sherpa/`, ignore file `.sherpaignore`, model cache `~/.cache/sherpa/`.
So: `pip install codesherpa` → run `sherpa init` → `import codesherpa`.
Scope decisions:
(a) `codesherpa/contracts/` files' import lines changed with the package
name — a §2.2-frozen surface touched ONLY under this explicit human
instruction; interfaces/signatures are byte-identical otherwise.
(b) Historical records keep the old name verbatim: EVAL_LOG.md (append-only
by its own charter), verification/ reports and A/B transcripts (they
describe runs of the artifact as it was then named). CLAUDE.md (the human's
governing spec) is also untouched; the mapping is recorded here and in
PROGRESS.md for fresh sessions: read CLAUDE.md's "repograph" as this
project — package now `codesherpa`, command now `sherpa`.
(c) Mechanical gotcha for posterity: a single-pass sed chain double-applied
(`sherpa.retrieve` matched inside freshly-written `codesherpa.retrieve` →
`codecodesherpa`); caught by import failure, fixed, and the final audit
greps for both stale module refs and nested artifacts.
(d) Local model cache moved (`mv ~/.cache/repograph ~/.cache/sherpa`), no
re-download. Suite green in-tree after each stage and from a clean
checkout (verified before merge).

## D38 — Embedding memory blowup on single-line mega-chunks (Phase 6 hardening finding)
Found dogfooding the ship flow: `sherpa sync` on a clone of THIS repo hung
with runaway memory (14–17 GB RSS, 61 min CPU; reproduced twice, killed by
the human). Diagnosis chain, with an isolated guarded repro:
(1) The repo's committed A/B transcript files (verification/ab/fixture/
*.stream.jsonl) are single-line files of 54–288 KB — under the 2 MiB
whole-file guard, not in any junk dir, so correctly indexed. (2) The
line-window fallback chunker had NO byte cap: a single-line file is one
window, so one 287 KB chunk. (3) The embedder's tokenizer truncates each
text to the model's max_seq_len (8192 for nomic) — ONE mega-chunk encodes
fine (measured 4.6 s / 1.8 GB RSS) — but sentence-transformers sorts by
length, so ALL the mega-chunks land in the same batch of 32; attention
memory is batch × heads × seq², measured 2.6 GB at batch 2 and extrapolating
to ~25 GB at batch 32 — the observed pathology. The ignore rules were NOT at
fault (sync itself: 142 files in 0.25 s; .venv untracked and also in
SKIP_DIR_COMPONENTS).
Fixes, each with a regression test:
(a) fallback chunker: hard `MAX_CHUNK_BYTES = 16384` — oversized windows are
split into contiguous byte slices (single-line 2 MB file → capped chunks,
full coverage, deterministic);
(b) engine: `ENCODER_MAX_CHARS = 8192` head-truncation of every text fed to
the encoder (chunk text AND query) — the engine-level bound that holds for
any input; no legitimate cAST chunk comes near it, so no cached vector
changes (no embed-tag bump);
(c) `.cache` added to SKIP_DIR_COMPONENTS (the one junk dir missing —
.venv/venv/node_modules/dist/build were already there);
(d) `sherpa sync` prints `indexing files done/total` progress (non-quiet,
>20 files) so long first syncs are distinguishable from hangs;
(e) batches already stream to the DB per batch (warm.embed_index →
engine.embed_chunks writes each vector immediately); RAM was transformer
activations, not accumulation — documented, not changed.
Related cleanup found during the same investigation: the rename sed turned
.gitignore's `.repograph/` into `.sherpa/`, so the legacy `.repograph/`
index dir became unignored and the rename commit accidentally tracked
7.5 MB+ of index binaries. Removed from tracking; `.repograph/` re-ignored
permanently; `sherpa init` now warns when a legacy `.repograph/` dir exists.

## D38-final — Corrected diagnosis: token-level clamp closes the memory hole (Phase 6)
D38's first fix (byte-cap fallback chunks + CHAR-cap encoder input) did not
close the hole: a clean-clone `sherpa init` still ran away (10–15.5 GB RSS,
reproduced live). Named-culprit instrumentation on the real engine path
(per encode call: chunk ids, paths, byte length, TOKENIZED length, current
RSS via ps before/after) identified the mechanism exactly:

- The char cap held (max 8,209 chars/text) but dense JSON tokenizes at
  ~2.6 chars/token, so texts reached **3,093 tokens**; ONE batch of 32 such
  texts took RSS 1.6 → 10.1 GB in a single forward pass (attention =
  batch × heads × seq²). A character cap is the WRONG UNIT.
- Verified independently on the trust_remote_code path: after clamping,
  `model.tokenize` of 8,192 chars of dense JSON returns exactly 1,024 input
  ids — nomic honors ST's max_seq_length; no tokenize-first workaround
  needed.
- Accumulation ruled out: 12 consecutive short-text batches hold current
  RSS flat at 1.45 GB (results stream to SQLite per batch; ST encode runs
  under no_grad; nothing retained across calls). The worst real batch peaks
  4.3 GB and falls back to 3.9 GB.

Fix: `ENCODER_MAX_TOKENS = 1024` — the engine clamps the loaded model's
max_seq_length (typical cAST code chunks are ~450 BPE tokens, so no cached
vector changes; only pathological data chunks are tail-truncated). The char
cap stays as a cheap pre-tokenization guard, and the D38 chunker byte cap
stays as defense in depth. Regression tests written failing-first:
max_seq_length clamp asserted on the load path, plus a REAL-nomic subprocess
test that embeds 16 dense-JSON texts and asserts peak ru_maxrss < 6 GB
(tests/test_embed_memory.py).

Proof on the reproducing case: clean-clone `sherpa init` on this repo now
completes 535/535 chunks in 137 s with **peak RSS 4.06 GB**
(/usr/bin/time -l). Note for the record: one "the fix failed" observation
during this investigation was a stale PRE-fix init process that had kept
running and was killed at 10.5 GB — the timed post-fix runs are the ones
above. The Phase 6 verifier's exploratory attacks must include a clean-clone
`sherpa init` with a memory ceiling.

## D39 — Compact-first search_code (human's B3 decision, Phase 6)
The human resolved BLOCKED B3: ship the token-diet as a product change and
re-measure. `search_code` now defaults to a **1500-token budget** and
returns **signature/breadcrumb + expand_id rows with no code bodies**
(`include_code=true` restores full rows); the tool description steers the
agent to expand() only the 1–2 hits that matter. Response-envelope trimming
(D18) unchanged and now binds at 1500. The frozen Retriever contract is
untouched (its search() default stays 4000 — this is MCP-layer presentation).
Measured in the A/B v2 rerun on the same 21 frozen tasks (EVAL_LOG; v1 entry
untouched per the harness honesty rules).

## D40 — B3 resolved by the human: SHIP with the measured v2 profile (post-Phase-6)
Final human decision on BLOCKED B3: ship. The §13 ≥50 % raw-token-reduction
threshold is NOT lowered and stays recorded as **MISSED** in EVAL_LOG and
the README (language unchanged, per instruction). Rationale for the record:
`tokens_total` in headless mode is dominated by client-side cache re-reads
and mismeasures real cost; the operative measures are billing-weighted cost
(−52.7 % on sizly, v2), whole-file reads (−55/−61 %), and solve rate
(20/21 vs 19/21) — all favorable with the D39 compact-first responses. A
≥50 % raw-token reduction remains an open target, to be re-measured on
large-repo benchmarks where navigation dominates harder (roadmap item).
BLOCKED.md is deleted per its own charter (it exists only while something
needs the human); B3's full history stays in git, EVAL_LOG (v1+v2 entries),
verification/ab/ab-results*.md, and D35/D39/this entry.

## D41 — CI latency gates: hardware calibration, not a threshold reduction (post-ship)
First CI run on GitHub's 2-core hosted ubuntu runner failed
`test_p95_warm_latency_reranker_on`: p95 = 1,764 ms vs the §13 500 ms gate.
Not a regression — the identical commit measures p95 178 ms on the machine
the §13 latency thresholds are defined on (Apple M-series; every EVAL_LOG
latency entry names that hardware). Human decision: latency gates are
hardware-relative; correctness gates are not. Implemented exactly that,
nothing broader:
- `SHERPA_LATENCY_BUDGET_SCALE` env var (default 1.0) applied ONLY to the
  two latency assertions in tests/test_eval_gate.py (500 ms warm, 200 ms
  router). All recall/MRR/memory/golden assertions remain unconditional
  and unscaled.
- ci.yml sets SHERPA_LATENCY_BUDGET_SCALE=4 on the suite step with an
  inline comment citing the 2-core-runner calibration and the measured
  1,764 ms. A future ~10x regression still fails CI even at scale 4.
- Both latency tests PRINT the measured p95 and the effective budget pass
  or fail, so CI logs surface latency drift on the runner over time.
- The unscaled gate remains enforced for every local/verifier run. §13
  thresholds themselves are untouched.
Also observed on that run and reported, not hidden: 1 skip ('...s...')
where the suite historically had zero — tests/test_embed_memory.py::
test_dense_json_batch_embeds_with_bounded_rss. Its skipif evaluates
`model_is_cached(nomic)` at COLLECTION time; on a cold-cache Linux runner
the model only downloads mid-suite (inside the eval gates), so the
real-model RSS regression test skips on that first pass. It executes
everywhere the cache is warm: all local runs, and CI runs after the first
green run saves the model cache (actions/cache saves only on success).
The max_seq_length clamp unit test beside it runs unconditionally.
Pre-declared flake policy (decided now so future sessions don't drift):
scale 4 = a 2,000 ms budget vs the measured 1,764 ms — only ~12 % margin on
a shared runner with noisy neighbors. If the latency gate flakes ONCE with
no code change, bump the scale to 5 in a one-line commit citing that run,
and STOP there — 2,500 ms still fails hard on any genuine ~3x regression.
No further bumps without a new DECISIONS entry explaining why the runner
class itself changed.

## D42 — Relicense MIT → Apache-2.0 + DCO contribution policy (human instruction, pre-public)
Relicense executed before the repo goes public. Clean because the sole-
copyright-holder assumption was VERIFIED, not assumed: `git log` authorship
and committer identity are 100 % Farhan Khwaja <farhan.khwaja@gmail.com>
(50/50 commits, no second identity, no co-author trailers) — nothing to
flag. Changes: full standard Apache-2.0 text in LICENSE (appendix
boilerplate filled: Copyright 2026 Farhan Khwaja); NOTICE file per Apache
convention; pyproject moves to a PEP 639 SPDX expression
(`license = "Apache-2.0"`, license-files incl. NOTICE; build-system bumped
to setuptools>=77 which introduced PEP 639 support — verified: built
metadata emits `License-Expression: Apache-2.0`); README license section
updated. CONTRIBUTING gains "Sign-off required (DCO 1.1, git commit -s,
developercertificate.org)" — provenance stays clean and the project keeps
the ability to make future licensing decisions (commercial licensing or
hosted services are explicitly possible); contributors retain copyright,
no CLA; maintainer commits predate the policy. Note: the user-referenced
"test asserting LICENSE exists" did not exist — added
tests/test_licensing.py so the legal posture is now pinned by the suite.
Historical records (CLAUDE.md §10's "LICENSE (MIT)" checklist line, past
verifier reports, EVAL_LOG) intentionally keep the old wording; PROGRESS
records "MIT at ship; relicensed Apache-2.0".

## D43 — Go language support (Phase A, feature/go-support)
Go joins Py/TS/JS/TSX following the "a language = a LanguageSpec + a query
file" architecture, with four Go-specific choices:
(a) **Receiver-scoped breadcrumbs.** Go methods are TOP-LEVEL declarations
(not nested like class methods), so recursion never hands them a scope;
cast.py surfaces the receiver instead: `path :: (Store) :: func (s *Store)
Save(...)` (pointer stripped). The same rule feeds `_node_name` when an
oversized method recurses.
(b) **Receiver-typed call resolution, evidence-authoritative.** go.scm emits
`@call.recv` (selector operand) and `@bind.name/@bind.type` (params — incl.
method receivers — `var x T`, `x := T{...}`, `x := &T{...}`). When a call's
receiver has a locally evident type, resolution consults ONLY that type's
methods; no match (interface value, external type) -> the edge is DROPPED —
type evidence is never overridden by name guessing. Pinned by a two-types-
one-method-name disambiguation test and an interface-parameter negative
test. Without evidence the ordinary §7.3 ladder applies, so a call through
a struct FIELD typed as an interface may still resolve by package-unique
name — documented best-effort, same as every other language; **interface-
satisfaction resolution is explicitly out of scope** (requires type
checking).
(c) **Package imports resolve to a representative file.** Go imports name a
package (module-qualified); the resolver suffix-matches progressively
shorter tails of the import path against project directories and represents
the package by its lexicographically first .go file (imports are
module-to-module edges, so any stable representative works). Aliased
imports bind the alias. Stdlib/external imports resolve to None.
(d) **Router morphology gained code-context shapes.** Go exported symbols
are single-capital PascalCase (`Flush`) — no snake/camel morphology — so the
Go stack-trace gold query missed the router fast path (measured 216 ms vs
the 200 ms gate). Tokens that appear call-shaped (`Flush(`), dot-prefixed
(`.Flush`), or receiver-shaped (`(*Archive)`) IN THE QUERY are now
identifier candidates regardless of casing; prose never uses those shapes,
preserving the D21 anti-hijack property (asserted by a new sentence-case
negative test).
Also: `String/Error/Len/Close/Write/Read` join the generic-name stoplist
(ubiquitous Go interface methods; receiver-typed and same-file/import
resolution still apply). Fixture v3 adds goexport/gorunner as APPEND-ONLY
commit 8 (earlier SHAs unchanged; FIXTURE_VERSION 2->3); history-anchored
recent-changes/MCP tests shifted to the 8-commit history (v2 precedent,
assertions equivalent). Gold set 35 -> 39 (additive; nl_hard ratchet
holds). Official gate on the extended set: hybrid 0.974/0.869 vs bm25
0.744 / vector 0.795, sole miss still q28 — GATE: PASS, thresholds
untouched.

## D44 — Protocol Buffers support (human instruction, Phase B)
Large-repo validation surfaced .proto files, previously line-window-
fallback only (gRPC monorepos interleave proto contracts with the Go/TS
code that implements them). Added first-class proto support following the
D43 recipe: chunker LanguageSpec (message/service/enum scopes — grammar has
no name FIELDS, so cast.py gained a generic first-`*_name`-child fallback
for scope naming) + graph/queries/proto.scm (messages/enums/services as
CLASS, rpcs as METHOD, root-relative import resolution with unique-suffix
fallback, message_or_enum_type references). proto is its own language
family: references resolve proto->proto ONLY — no linking to generated
Go/TS bindings (same never-guess principle as the D43 interface non-goal),
pinned by a cross-family negative test (tests/test_proto_support.py).
Retrofit note: on an already-built index, a warm `sherpa sync` picks up
proto symbols via the D19 graph recompute with no re-embedding; chunk
shapes for pre-existing proto blobs remain line-window (content-addressed
skip) and re-chunk naturally on first content change.

## D45 — Go name-repetition fixes: router ranking, size-aware blend, package-qualified receivers (post-Phase-B)
User question: "improve Go CHUNKING because *Service repeats?" Diagnosis
said no — chunk shapes were never the problem (path in every breadcrumb);
the repetition (Go convention names like `Service`/`Client`/`Opts` defined
dozens of times across packages in a large monorepo) bites in the ROUTER
and the rerank BLEND. The measurements motivating these fixes were taken
on a private large-repo venue that has since been retracted from all
records; quantitative re-validation runs on a public venue
(grafana/grafana) — pending below. Three fixes, per the approved plan:
(a) **Router anti-hijack** (measured failure: a stack-trace query mixing a
convention receiver with a rare function returned only convention-name
definitions): tokens processed rarest-first; per-token definition fan-out
capped at 3; definitions whose file path matches a path-like fragment of
the query itself (stack traces carry package paths) rank first;
convention-name tokens (>8 defs) floor below every specific token. The
motivating trace went MISS -> rank 0, single-digit ms. Bare common-name
lookups still answer (test-pinned).
(b) **Size-aware CE/vector blend** (measured failure: hybrid ranked below
bm25-only at ~10x fixture scale): `rerank_blend_vector_weight` defaults to
None = auto — 4.0 up to 512 active blobs (D27 fixture grid holds), 1.0
above (at scale the dense channel degraded and w=4 dragged hybrid below
bm25; w<=1 restored hybrid >= bm25; explicit float pins). Control
experiment: swapping nomic for MiniLM left the vector-only ranking
essentially unchanged — the dense collapse was corpus-driven
(near-duplicate sibling files), NOT the model; D33's nomic default stands.
(c) **Package-qualified Go receiver breadcrumbs**: `(goexport.Store)`
instead of `(Store)`; EMBED_TEXT_VERSION 1 -> 2, so D30b invalidation
re-embeds indexes once on next sync (minutes to tens of minutes with index
size).
Fixture gate re-verified PASS in the full suite (auto-blend resolves to
w=4 there); golden + GOLDEN_DEEP green.
Plan-review adjustments applied:
(1) fan-out/ambiguity thresholds are RetrievalConfig fields
(`router_token_fanout`, `router_ambiguous_defs`) with the tuned-on-one-repo
rationale inline; boundary test pins exactly-8 (specific) vs 9 (ambiguous);
a trace-hijack regression also runs against the REAL fixture store (where
it exposed that a small file is one chunk — the assertion tests chunk
content, not rationale text).
(2) the one-time re-embed announces itself before the pass
("embed text format changed (v2): re-embedding N chunks, one time") and
hook-triggered quiet syncs DEFER the invalidation entirely (old vectors
stay serviceable; `invalidation_pending()` + `defer_invalidation=` in
warm.embed_index, test-pinned) — a routine pull never silently absorbs a
long re-embed.
(3) blend-weight choice must be tuned on one query set and CONFIRMED on a
HELD-OUT set mined from different commits before the config is final; if
the held-out set disagrees, that disagreement is the finding and the more
conservative config wins. Status: re-validation on grafana/grafana pending
(tuning + held-out sets to be mined from its real bug-fix history).

## D46 — `sherpa gain`: local usage analytics with an honest-measurement design (feature/gain)
Launch-blocking feature (human spec). One `usage` table in the index DB
(observational — EXCLUDED from golden projections: a rebuilt index has no
memory of who queried it; pinned by test_gain.py) populated by a SINGLE
wrapper at the MCP dispatch point (server.py `_tool`), never per-tool code.
Recording is best-effort by contract: any failure logs a warning and the
query succeeds anyway (test-pinned via a raising monkeypatch).
Privacy invariants, test-pinned by inspecting EVERY column of populated
rows: no raw query text (sha256 only), no code, no file PATHS — paths of a
proprietary repo are sensitive, so only a distinct-path count and their
summed full-file token estimate are stored. `analytics: bool = True` on
RetrievalConfig (local-only; False disables at dispatch).
Measurement honesty: facts (queries, latency, tokens served, expand rate)
are reported as counts; "context avoided" is a labeled COUNTERFACTUAL
ESTIMATE — Σ full-file tokens of the distinct files served chunks came
from (blobs.size_bytes/4, same len/4 heuristic as estimate_tokens; no
tokenizer dependency) minus Σ tokens served. The word "estimated" must
appear adjacent to that number in every rendering (terminal + HTML card +
HTML methodology note) — asserted by tests. Rationale for not claiming
"tokens saved": the A/B benchmark (EVAL_LOG Phase 6) showed agent-loop
cache reads dominate raw token counts; a retrieval layer can only state
the counterfactual, so it says so.
`path_taken` attribution: search_code reads HybridRetriever.last_search_path
("router"|"dense", set observationally in search()); graph tools are
"graph"; expand/index_status/recent_changes are NULL (n/a). expand rows set
expanded=1; tying an expand back to its originating search was rejected as
not-cheap (needs a server-side expand_id→query map; revisit if the expand
rate number proves insufficient).
`sherpa gain --html` is a self-contained single file: inline CSS + static
hand-rolled SVG (bar chart + stroke-dasharray donut), zero JS, zero network
requests (test: no http(s) outside comments) — screenshots cleanly, dark
theme.

## D47 — Partial-AST salvage: degrade at declaration granularity, not file granularity (fix/partial-ast-salvage)

**Problem (measured, not hypothetical).** `chunk_ast` was all-or-nothing: any
`root.has_error` discarded the entire AST and line-windowed the whole file.
On grafana/grafana `pkg/services` (1,954 Go files) 66 files (3.38%) trip
`root.has_error`, and inside them **89.6% of top-level declarations (989 of
1,104) parse perfectly** — all thrown away.

The dominant cause is not ours to fix: grafana shadows Go's builtin `new` with
a generic helper `func new[T any](v T) *T`, but the tree-sitter Go grammar
hard-codes `new(` as taking a TYPE, so every `new(<expression>)` becomes an
ERROR node *nested inside a function body*. Other repos will hit other grammar
gaps; the general failure mode is "one bad expression costs a whole file its
structure". It also blocks working-tree indexing: a file being actively edited
almost always has a transient syntax error, i.e. we would offer zero structure
exactly when the developer most needs it.

**Design.** On `root.has_error`, `_salvage()` partitions the file over root's
child *extents* (the same rule `_split` already uses: child *i* runs to child
*i+1*'s start, so interstitial text stays with the preceding child).

- child with `has_error == False` -> normal `_split` recursion: real cAST
  chunks, full breadcrumbs, Go receiver scopes (D45) and all.
- child with `has_error == True` -> `_line_window_pieces()` over just that
  extent, breadcrumbed `path :: <decl> :: L<a>-<b> (syntax errors)` so no
  consumer mistakes a guessed parse for a verified signature.

**Byte-exactness (the hard part).** §7.2 requires that a blob's chunks rejoin
into the original bytes. Two things protect it: (1) the salvage partition is
built from the *same* extent rule as the clean path, so clean and tainted
regions abut exactly with no gaps; (2) `_line_window_pieces` deliberately does
NOT reuse `fallback.chunk_lines`, because that function overlaps its windows by
`OVERLAP_LINES=20` — fine when it owns the whole blob, fatal when interleaved
with cAST chunks. The salvage windows are a strict non-overlapping partition
(still capped at `MAX_CHUNK_BYTES`, D38). `_merge` additionally refuses to glue
a clean piece to a tainted one, so no chunk inherits a breadcrumb that lies
about half its content. Tested directly (`tests/test_chunker_salvage.py`) and
asserted on all 54 real salvaged grafana files during measurement.

**Threshold — counted in declarations, not bytes.** `MAX_TAINTED_DECL_FRACTION
= 0.5`: give up if more than half the top-level nodes are error-tainted. The
first implementation used a tainted *non-whitespace byte* fraction and it was
wrong: one 3,000-line tainted test function is 90%+ of a file's bytes while the
47 declarations around it parse perfectly. At a 0.5 byte threshold, 25 of the
66 grafana files fell back wholesale; at a 0.5 *declaration* threshold, 0 do
(measured max tainted-declaration fraction across all 66 files is exactly
0.500, median 0.128). Declaration share measures how much *structure* the
parser lost, which is what salvage actually depends on.

Two further wholesale-fallback guards:
- an ERROR/MISSING node **directly under root** -> fall back wholesale. This is
  the "top-level structure genuinely destroyed" case: the declaration
  boundaries we would salvage against are themselves suspect. Contra the
  briefing's measurement, this does occur on grafana — 3 of the 66 files, one
  with root-level ERROR spans of 2.6 KB straddling several test functions.
  Conservative and revisitable: relaxing it (treating root-level ERRORs as just
  another tainted extent) would salvage ~199 more clean declarations, at the
  risk of breadcrumbing text the parser re-synchronised in the wrong place.
  Not a regression either way — those files line-window exactly as before.
- no clean top-level child in `spec.definition_types` -> nothing structural to
  salvage, fall back (9 grafana files, all 3-4 declaration test files whose
  only clean children are `package`/`import`).

**Measured result (grafana/grafana pkg/services, same corpus, before -> after).**

| | before | after |
|---|---|---|
| files with `root.has_error` | 66 | 66 |
| ...salvaged (partial AST) | 0 | 54 |
| ...wholesale (root-level ERROR) | 66 | 3 |
| ...wholesale (over threshold / no clean decl) | — | 9 |
| clean top-level declarations in real cAST chunks | 0 | **654 of 989 (66.1%)** |
| all clean top-level nodes in real cAST chunks | 0 | 1,063 of 1,520 (69.9%) |

**Eval impact: none, and that is expected.** `eval/run_eval.py --mode all` on
the fixture is unchanged (hybrid recall@5 0.974, MRR 0.869 — identical to
main), because the miniproject fixture contains no syntactically-broken files.
The win is on real repos with grammar gaps, quantified above; no threshold was
touched. Full suite 351 -> 362 (11 added, none modified or removed).

### D47a — the root-level-ERROR relaxation was TAKEN (owner decision, same branch)

The original D47 above shipped the conservative rule: an ERROR/MISSING node
directly under root triggered wholesale fallback, on the theory that top-level
declaration boundaries were then untrustworthy. That entry recorded the
measured cost of the choice (~199 recoverable declarations) and flagged it as
revisitable. **The repo owner reviewed the tradeoff and took the relaxation.**
The history above is left intact; this is the amendment.

**Change.** A root-level ERROR/MISSING child is now just another tainted
extent: its bytes go to line windows exactly like any nested-error region, and
its clean siblings — whose subtrees the parser confirmed error-free — keep
their cAST structure. No special-casing was needed in the loop, because
`has_error` is already True for ERROR/MISSING nodes, so they count as tainted
in both the threshold and the piece-building pass; the change is the deletion
of the early-out. The other two guards are untouched:
`MAX_TAINTED_DECL_FRACTION = 0.5` (declaration share, not bytes) and "no clean
`definition_types` child -> wholesale".

**Justification (the deciding case).** `pkg/services/ngalert/models/testing.go`
is 45.7 KB with 222 top-level nodes, 210 of them clean. Its entire root-level
damage is a **3-byte** ERROR extent. The conservative rule discarded all 210
clean declarations to avoid a hypothetical mis-attribution; the relaxation
recovers all 210. Discarding recoverable structure to avoid a hypothetical is
the wrong trade, and the fallback safety still applies to whatever is genuinely
broken — a top level that is really destroyed trips the declaration-share
threshold anyway (test-pinned).

**Re-measured (grafana/grafana pkg/services, 1,954 Go files, same corpus).**

| | conservative (D47) | relaxed (D47a) |
|---|---|---|
| files salvaged (partial AST) | 54 | **57** |
| wholesale: root-level ERROR | 3 | **0** |
| wholesale: no clean declaration | 9 | 9 |
| clean top-level **declarations** in cAST chunks | 654 / 989 (66.1%) | **842 / 989 (85.1%)** |
| all clean top-level nodes in cAST chunks | 1,063 / 1,520 (69.9%) | **1,348 / 1,520 (88.7%)** |

The 9 remaining wholesale files are all 3-4 declaration test files whose only
clean top-level children are `package`/`import` — nothing structural to salvage.

**Byte-exactness re-verified on every one of the 57 salvaged files** (strict
partition: starts at 0, ends at EOF, no gap or overlap, rejoins to the original
bytes), including the three that the conservative rule had rejected:

| file | size | decls | clean | recovered | root-ERROR extents (bytes) |
|---|---|---|---|---|---|
| `ngalert/api/api_provisioning_test.go` | 127.6 KB | 57 | 51 | 42 | 12682, 5, 5, 3 |
| `ngalert/api/api_ruler_test.go` | 55.8 KB | 49 | 40 | 33 | 2651, 3, 1927, 5, 1913 3 |
| `ngalert/models/testing.go` | 45.7 KB | 222 | 210 | **210** | 3 |

The straddling case is real and is the one that most stressed the partition:
`api_ruler_test.go` has root-level ERROR extents of 2,651 / 1,927 / 1,913 bytes
covering several test functions each. All are line-windowed contiguously and
reassemble byte-exactly; both files are also deterministic across repeat runs.
Synthetic equivalents of both shapes (tiny stray-brace ERROR with clean
declarations on either side; ERROR swallowing several declarations) are pinned
in `tests/test_chunker_salvage.py`.

**Eval gate unchanged** (fixture has no broken files): hybrid recall@5 0.974,
MRR 0.869. Thresholds untouched.

**Test removed as superseded (not because it was failing).** Implementing the
relaxation made `test_root_level_error_still_falls_back_wholesale` — added by
this branch's own first commit, fe02e07 — assert the exact opposite of the
decided behavior. It was **deleted**, on the repo owner's explicit decision,
and the reasoning is recorded here so the removal is auditable:

- The test does **not** exist on `main`: `git cat-file -e
  main:tests/test_chunker_salvage.py` fails ("exists on disk, but not in
  'main'"). It never guarded shipped behavior; it was introduced by fe02e07 on
  this same unmerged branch.
- CLAUDE.md §2.1's ratchet protects tests encoding *verified behavior on main*.
  This assertion documented the deliberately-conservative half of a design the
  owner has now explicitly reversed. It is **superseded by a decision, not
  weakened to make a failing build pass** — the distinction is the point of
  this note.
- Coverage strictly increases: one assertion removed, five added. Among them,
  `test_unterminated_declaration_at_eof_salvages_the_rest` pins the INVERSE
  behavior on the deleted test's *exact* input (`func ((( broken`), so that
  input is still exercised — now asserting salvage, byte-exactness and
  determinism instead of wholesale fallback.
- It was deleted rather than rewritten in place: the name asserts the opposite
  of what now happens, and a renamed rewrite is delete-plus-add with a
  confusing history.

**Observed risk, NOT caused by this branch: p95 warm latency exceeds the §13
budget on real repos.** Recorded here because it surfaced during this branch's
verification and needs its own change; the next session should find it.

| measurement | config | p95 | §13 budget |
|---|---|---|---|
| fixture, full suite under load (this branch) | shipping default | 502.5 ms | < 500 ms |
| fixture, isolated on a quiet machine | shipping default | 259.3 ms | < 500 ms |
| grafana index, 17,495 chunks (owner, independent) | shipping default (auto blend + rerank) | **614 ms** | < 500 ms |
| grafana index, 17,495 chunks (owner) | w=2 / w=4 | **826 / 780 ms** | < 500 ms |

The two data points are the same phenomenon at different scale: the gate passes
on the 39-query fixture and fails in the field. This branch cannot be the cause
— the miniproject fixture contains no syntactically-broken files, so salvage
never triggers there and its chunk set is byte-identical to main's (the eval
table is unchanged at 0.974 / 0.869 across both). Deliberately NOT addressed
here: fixing it means touching the blend/rerank path, which is out of scope for
a chunker change and would muddy this branch's attribution.

> Renumbering note (2026-07-18): D48/D49/D50 below were originally written
> as D47/D48/D49 on this branch, in parallel with `fix/partial-ast-salvage`
> claiming D47/D47a for partial-AST salvage (earlier by commit time, so it
> keeps the number). Commit messages on this branch (`f0db70f`, `3b36e64`,
> `8566c51`, `a7d0d2b`) still say D47–D49; they are not rewritten because
> that would break their GPG signatures. Map: cache=D48, bench=D49, Go
> import fix=D50.

## D48 — Per-blob graph extraction cache (feat/bench-and-graph-cache)

Resolves the `TODO(upgrade)` that stood at the top of `graph/index.py`:
`sync_graph()` re-parsed the FULL active set on every sync, so a repo with
thousands of files paid a complete tree-sitter pass even when nothing changed.

**What is cached, and what deliberately is not.** D19 remains true and
unweakened: symbols and edges are a *global* function of the active file
mapping, so the graph tables are still recomputed and REPLACED every sync, and
the cross-file resolution pass (`extract.
_resolve_project`) still runs over the whole active set. What is cacheable is
tree-sitter **pass 1** — definitions, call/reference sites, imports, Go local
types and receivers. Those are a pure function of (blob bytes, language):
path-independent, hence content-addressed like every other table (§4).

`_FileFacts` was refactored to hold `path`/`blob_hash`/`language` instead of a
`SourceFile`, deliberately dropping any reference to the file's bytes — if pass
2 could reach the bytes, the cache could not skip reading the blob at all.
Payloads are JSON in a new `graph_facts(blob_hash, language, facts)` table,
keyed by language as well as blob because one blob may be reachable at paths
with different extensions (`.ts` vs `.js`) and the language selects the grammar.
`decode_facts` re-derives the path-dependent trimmings (module node, file_path)
so one cached row serves a blob at any number of paths.

**Invalidation** follows the `embed_tag` pattern (D30b) exactly, via
`meta['graph_facts_tag'] = extraction_tag()`:

    v{GRAPH_FACTS_VERSION}|q={sha256 of all queries/*.scm}|tree-sitter=X,tree-sitter-language-pack=Y

Three independent triggers. The manual `GRAPH_FACTS_VERSION` covers changes to
what pass 1 collects; the query digest covers `.scm` edits automatically; the
distribution versions cover grammar upgrades. The last two are automatic on
purpose — the Golden Test compares two runs of the SAME code, so it structurally
cannot catch a stale payload written by an older sherpa, and relying on a human
to remember a version bump was the one failure mode that would silently corrupt
symbols. On tag mismatch the whole table is dropped. Rows are never otherwise
pruned: blobs are never deleted, so a blob that becomes active again is free.

**Correctness.** `tests/test_graph_facts_cache.py` pins the load-bearing
invariant directly (`extract_project_cached(...) == extract_project(...)`),
payload path-independence, tag composition, stale-tag wipe, that a no-op sync
parses ZERO blobs, that an edit reparses exactly one, and an incremental-vs-
rebuild echo of the Golden Test aimed at the graph tables. Golden Test green in
both normal and `GOLDEN_DEEP=1` mode.

**Measured** (grafana `pkg/`, 7,032 files / 6,322 blobs / 53,200 symbols /
286,774 edges, same machine, back-to-back; full numbers and the isolation of
each change in EVAL_LOG.md):

| | cold sync | no-op re-sync |
|---|---|---|
| main | 187.85 s | 164.93 s |
| + D48 + D50 | 20.17 s | 7.52 s |

Honest isolation on a 2,000-file subset: the cache ALONE moved a no-op sync
30.9 s -> 29.5 s (1.05x). Its real contribution only became visible after D50
removed a quadratic import-resolution hot spot that dominated everything:
with D50 in place the cache moves 4.65 s -> 1.90 s (2.4x). Reported this way
rather than claiming the combined 21.9x for the cache alone.

## D49 — `sherpa bench` becomes a real command (feat/bench-and-graph-cache)

`bench` was the last advertised-but-unimplemented subcommand (a stub returning
exit 2). It now measures two things on real data:

* **indexing** — a genuine cold index of the current repo into a THROWAWAY
  database, then a second sync to time the incremental path. The repo's own
  `.sherpa/index.db` is never opened for writing: benchmarking must not disturb
  the live index.
* **retrieval** — real queries through the existing index and the real hybrid
  pipeline; p50/p95 overall and split by path taken (router/dense), labeled
  with the §13 gates. A warm-up query is excluded so model load is not counted
  as query latency.

No mock data (§2.5): queries are either read from `--query-file` or sampled
from the index itself (most-referenced definitions, deterministic order), and
the output states which. Nothing is printed that was not measured — e.g. no
throughput line when elapsed time is zero.

`tests/bench_indexing.py` was NOT duplicated: its logic moved to
`codesherpa/bench.py` and the script is now a thin CLI over
`bench_synthetic()`, so `sherpa bench --synthetic` and the EVAL_LOG reference
workload are the same implementation. Failure modes mirror `search`/`gain`:
a friendly one-line message and exit 1 for a missing index or non-repository,
never a traceback.

**Test-probe move.** `test_unimplemented_subcommand_exits_nonzero` probed
`bench` as the last unimplemented command. With no unimplemented command left,
the probe moves — as it did in D5 (status -> search) and D29 (search -> serve) —
to an unknown subcommand, the nearest remaining "sherpa must refuse a command
it cannot serve" case. Assertions are not weakened: still exit code 2, still an
explanatory stderr message, plus a new assertion that no traceback is printed.
Two tests were added for the new behavior. Suite: 351 -> 363, none removed.

## D50 — Go import resolution was quadratic (feat/bench-and-graph-cache)

Found while measuring D48, not looked for. `_go_resolve_import` scanned EVERY
project path — calling `posixpath.dirname` on each — for every candidate tail
of every import. On grafana's `pkg/` that was 113 MILLION `dirname` calls per
sync, 98% of total sync wall-time, and it dwarfed the change I was trying to
measure. It also made large Go repos effectively unindexable: a 7,032-file tree
took over three minutes per sync, and full grafana (15,088 graph-language
files) never completed.

Fixed by building `directory -> lexicographically-first .go file` once per
project path set (`lru_cache(maxsize=4)` on the frozenset) and looking tails up
in it. Semantically identical — the minimum is the same element the old
`sorted(...)[0]` returned — so this is a pure optimization; the Golden Test and
the Go extraction tests pin that. Measured: no-op sync on grafana `pkg/`
164.93 s -> 7.52 s combined with D48; D50 alone accounts for 30.9 s -> 4.65 s
on the 2,000-file subset (6.6x).

Not generalized to the other languages: Python/TS/proto resolution is already
set-membership or a single suffix scan, and only Go's module-qualified paths
require the tail search that made the scan quadratic.

## D51 — Owner-approved issue/PR workflow for Phase B

Decision: the selected GitHub issue and Phase B tracker (#18) define current work scope; AGENTS.md is the shared handoff between the implementation agent and independent reviewer. Preserve the existing charter and tests/evaluation/Verifier gates; replace autonomous merges with review by a designated independent non-implementing reviewer (Codex by default) and explicit owner merge authorization. The owner may assign or swap roles; the implementer may not review their own patch as the required independent reviewer. Keep standard-runner CI in place, paid benchmarks opt-in, historical results append-only, and Swift (#20) deferred until after the core foundation. Use `Refs #<issue>` and close only after verified merge. This is a workflow decision, not a claim of any code fix, benchmark improvement, successful verification, or release. Effective on merge of the documentation PR.

## D52 — MCP, Tree-sitter, and Transformers compatibility (issue #22)

Keep `mcp>=1.2,<2` because the project uses v1 imports. The owner verified
that MCP 2.4.0 breaks those imports and 1.30.0 restores them.

Pin `tree-sitter==0.26.0` and `tree-sitter-language-pack==1.12.2` together.
The owner verified that JavaScript query compilation failed with 0.27.0
and 2.2.0 respectively, while all five language queries compiled with the
pinned pair. These exact pins provide a conservative, tested baseline.

Constrain `transformers>=5.16,<5.17` explicitly at runtime. The default
Nomic embedding model requires `get_extended_attention_mask`, which is
absent in Transformers 5.27.1. The exact release that removed it is unverified.
The owner reports that installing 5.16.1 restored compatibility and both
the previously failing memory test and the full suite passed. The range
allows patch updates within the verified minor series.

Broader dependency management remains in issue #9.

## D53 — Atomic index publication, snapshot reads and a safe sync lock (issue #8)

Scope: issue #8 only. No file under `codesherpa/contracts/` changed; no
existing test changed; no ranking change; no new dependency. Plan and both
independent plan reviews (F01–F08, R01–R05) were approved by the owner
before implementation; owner decisions O1–O9 are recorded at the end.

### What was wrong (in `2482ec7`; see "Failing-first evidence" below for what the tests do and do not reproduce)

A sync published through ~8 separate commits. A failure between them left a
known blob with no chunks that was then skipped forever, new chunks served
with the old graph, or an empty graph. Readers took one snapshot per SQL
statement, so one tool call could mix two publications. The lock was broken
on file age alone (600 s) even when its owner was alive, the break was
stat-then-unlink (two contenders could both win), and `release()` unlinked
whatever was at the path. HEAD was read before the lock and the tree after
it, so `last_sync_head` could name a commit other than the indexed tree.

### Decision

**Stage, then publish once.** All of a sync runs under the sync lock against
one commit resolved once (`resolve_head`):

1. *Reconcile* staging rows left by an interrupted sync.
2. *Stage*: parse and chunk outside any transaction; write each new blob to
   `staged_blobs` / `staged_chunks` in one short transaction. These two
   tables are additive (`CREATE TABLE IF NOT EXISTS`), no reader query, FTS
   table or contract method references them, and `SCHEMA_VERSION` stays
   `"1"`. A staged blob is therefore invisible to results **and to BM25
   statistics** (the first review's F01: staging into `chunks_fts` as
   "inactive" would have changed published ranking).
3. *Compute* the cross-file graph and its digest in memory.
4. *Publish* in ONE `BEGIN IMMEDIATE` transaction: move staged rows into
   `blobs` / `chunks` / `chunks_fts`, apply the activation delta, replace
   the `HEAD` file map, replace `symbols` / `edges`, write `last_sync`,
   `last_sync_head`, and the generation. `COMMIT` is the publication point.

Staging reuse is restricted to an identical path and language, because chunk
rows carry `file_path` and a path-bearing breadcrumb (an existing property,
owned by #11) — #8 adds no new instance of it.

**Generation identity.** `meta['index_generation']` increases only when the
published view changed, so a no-op sync is still exactly idempotent.
`meta['publication_record']` (JSON: protocol, generation, head, graph_tag,
graph_digest; no timestamp) is written in the publish transaction and is the
only input to that decision. Each sync hashes the **stored** `symbols` /
`edges` with the same canonical sha256 used for the computed graph; a
mismatch with the record means something other than this protocol wrote the
graph (a pre-#8 binary), and forces a bump. Row counts are not used: a
foreign rewrite with identical counts is detected (R01).
`graph_facts_tag` is cache compatibility only and takes no part in the
decision; the published extractor identity is `record.graph_tag`.

**Readers see one published generation.** The *published view* is: rows
reachable through `blobs.active = 1`, the `HEAD` file map, `symbols`,
`edges`, sync metadata and the generation, as of one WAL snapshot.
`SQLiteIndexStore.read_snapshot()` (nested-safe, pinned by an immediate
read, always rolled back) is applied through `store/snapshot.py::
published_view` inside every public `HybridRetriever` and `SymbolGraph`
method, around each MCP tool body and in `sherpa status`. `expand()` returns
a chunk only while its blob is active; MCP reports `stale expand_id`
(re-run the search) separately from `unknown expand_id`, and returns no code
for either. The small-index blend weight is recomputed when the generation
changes. `sherpa status` / `index_status` separate published counts from
cache (total and staged) and report `STALE` with both commits when HEAD is
ahead of the index.

**Transactions.** The connection runs with `isolation_level=None`; every
`BEGIN` / `COMMIT` / `ROLLBACK` is explicit. `store.transaction()` is
`BEGIN IMMEDIATE` at the outermost level and a `SAVEPOINT` when nested, so
an inner failure caught by its caller cannot commit partial inner work; a
failed `COMMIT` rolls back and leaves the store usable; a write inside a
read snapshot is refused up front. Opening an existing database performs no
write, so a reader can connect while a publication is in flight. One
connection belongs to one thread and one operation at a time (the MCP SDK v1
calls synchronous tools inline on the event loop — verified in the installed
package; a test issues overlapping calls to pin it).

**Lock.** `fcntl.flock` on the lock file; the kernel releases it when the
holder dies, so there is no age rule and no stale-break race. The file is
opened with `O_NOFOLLOW`, must be a regular file with a single link and must
still be the occupant of the path (`lstat` identity); nothing is written or
truncated before those checks and the `flock` succeed. A symlink, hard link,
directory or FIFO at the lock path raises `LockPathError` and the other file
is left byte-identical (R02). Release is descriptor-owned and idempotent and
unlinks the path only if it is still the inode that was locked.
Rejected: a PID/heartbeat lockfile — liveness by heuristic, more code for a
weaker guarantee.

**Embedding writer.** Exclusion lives in `embed_index()` — the one boundary
every embedding writer crosses (CLI and eval factory) — on
`<db>.embed.lock`. Exactly one acquisition per pass; after releasing, the
holder re-counts missing vectors and re-acquires if any appeared, which
closes the lost-wakeup window where a hook publishes, finds the lock busy
and skips (R03). Foreground callers wait; hook syncs skip. The sync lock is
never held while embedding; inference runs outside any transaction and each
batch commits on its own. Completion is defined, with no time bound, as the
next successful *eligible* pass:

| State | Cleared by | Meanwhile |
|---|---|---|
| missing vectors | any pass with the model available locally (a foreground pass may download it) | lexical + symbol results, reported as `warming` |
| invalidation pending (stored tag ≠ current) | a foreground `sherpa sync` / `init` only (hooks keep deferring — D30/D45 unchanged) | old vectors stay usable, reported as `stale` |

If the stored vectors come from a different **model** than the retriever's,
the dense channel is skipped for that call and the response says
`incompatible`; vectors of two models are never compared.

**Usage rows are best-effort.** `gain.record_call` sets SQLite's busy
timeout to 150 ms for its insert and drops the row if the write lock is
still held, so a publication cannot add seconds to a tool response. The
150 ms is the SQLite busy-handler budget for that one statement, **not** a
bound on end-to-end latency: the lookups before the insert, Python and
scheduler overhead and the timeout's own granularity come on top. Measured
for a blocked call: 184–199 ms (independent Verifier), and max 177 ms in the
publication-loop run (EVAL_LOG). The timing design is unchanged by the
review; only this description is corrected.

A usage row is also **not** a statement about one index generation.
`record_call` runs after the tool's read snapshot has closed and looks up
file sizes (`files_spanned_tokens`, the input to the "context avoided"
estimate) against the file map current at that moment. If a publication
lands in between, the row combines a response from generation N with file
sizes from N+1. Index state is unaffected; the estimate was already labelled
an estimate. Accepted as a property of best-effort telemetry, not
redesigned. A drop logs one warning with the tool name and a
count only, and the count is persisted with the next successful insert
(`meta['usage_dropped']`). `sherpa gain` always states that recording is
best-effort and that totals are a lower bound; a zero counter is never
presented as proof of complete telemetry (drops in a process that exits
first are not persisted). Any write-up citing usage data must say so.

### Crash recovery and legacy repair

| Interrupted | Left behind | Next sync |
|---|---|---|
| while staging | complete staged blobs; published view and ranking untouched | reuses them, continues |
| while publishing | nothing (rolled back) | recomputes and publishes |
| while embedding | completed batches | embeds the rest |
| lock holder killed | lock file with no kernel lock | acquires immediately |

A pre-#8 index may hold a non-empty blob with no chunks. It is detected on
every sync (an indexed probe over the desired blobs — no once-only marker
that a downgrade could make stale), re-chunked into staging and published
atomically with a generation bump; nothing is deleted first. Every crash
window of the old publication sequence converges in one new-version sync
(`tests/test_migration.py`).

### Upgrade and rollback (mixed versions are unsupported)

Old and new versions must never **write** the same index at the same time.
"Writers" are: `sherpa init` / `sync` (including the git hooks), embedding
passes, and eval/bench processes (`eval/run_eval.py`,
`build_eval_retriever`). An **old-version embedding pass holds no lock of
any kind** — neither version can see it through a lock — so both procedures
start with a process check, not a lock check.

*What `sherpa status` (new version) says about writers.* Its last line asks
the kernel, because a lock **file** proves nothing:

    writers:    sync lock free · embed lock free

- `free` — no live new-version writer. A lock file abandoned by a killed
  new-version writer is reported `free` and removed by this command.
- `held by pid N` — **confirmed**: that process holds the kernel lock. Wait
  for it or stop it.
- `possibly held by pre-upgrade sherpa pid N (unconfirmed: no kernel lock)`
  — a lock file written by an old version, whose PID is alive. Either an
  old-version sync is running, or the file is abandoned and the PID has been
  reused by an unrelated process. Nothing on disk can tell which. sherpa
  refuses the lock for as long as that PID lives and never takes it on age.
  When no index exists yet the same line is still printed (with "no index
  found"), as long as `.sherpa/` exists.

**Upgrade (old → new)**

1. Stop triggering syncs for the repository (no git operations that run the
   hooks; stop eval/bench runs).
2. Process check — confirm nothing old is still writing, including an
   embedding pass: `pgrep -fl sherpa` and `pgrep -fl run_eval` show no
   process for this repository. Wait for or stop any that are.
3. Install the new version.
4. Run `sherpa status`.
   - Both locks `free`: continue.
   - `possibly held by pre-upgrade sherpa pid N`: step 2 already established
     that no old-version sherpa is running, so the file is abandoned. Run
     `sherpa sync --recover-legacy-lock` once (it replaces step 5).
   - `no index found` and both locks `free` (or no writers line, because
     `.sherpa/` does not exist): nothing to migrate; run `sherpa init`,
     which builds the index, installs the four hooks and updates
     `.gitignore`. Skip step 5.
   - `no index found` **and** `possibly held by pre-upgrade sherpa pid N`:
     `sherpa init` cannot get past the lock (it waits 30 s and fails with
     the legacy-lock message; it has no recovery flag). Run
     `sherpa sync --recover-legacy-lock` once — it takes the lock over and
     builds the index, but a sync never installs hooks or touches
     `.gitignore` — **then run `sherpa init`** to install the hooks and
     update `.gitignore`. `sherpa init` is safe to run on the index the
     recovery just built. Skip step 5.
5. Run `sherpa sync`. The first new-version process adds the two staging
   tables; this sync repairs anything an interrupted old sync left behind.
6. Restart running MCP servers to get snapshot reads (an old server keeps
   reading correctly, statement by statement, as before).

**Rollback (new → old)** — the order matters: the lock check must be done
with the **new** version still installed.

1. Stop triggering syncs for the repository, as above.
2. Process check, as above (new-version embedding passes hold
   `index.db.embed.lock`, old-version ones hold nothing).
3. **Before uninstalling**, run `sherpa status` with the new version and
   require `sync lock free · embed lock free`. This is also what removes a
   lock file left by a killed new-version writer. The old version cannot
   probe the kernel lock: it would treat such a file as a live lock, fail
   each sync after its 30 s wait, and only break it once the file is 600 s
   old.
4. Confirm no lock file remains: neither `.sherpa/index.db.lock` nor
   `.sherpa/index.db.embed.lock` exists.
5. Install the old version.
6. Run the old `sherpa sync` — or `sherpa init` if there was no index. The
   old version reads the database unchanged: the staging tables and the new
   `meta` keys are ignored and staged blobs are invisible to it.
7. If step 3 was skipped and the old `sherpa sync` reports a lock timeout:
   repeat the process check, then delete `.sherpa/index.db.lock` by hand
   (the old version has no safer tool), or wait 600 s.

After a rollback the old version can reintroduce the old defects. On
re-upgrade (the upgrade procedure above) the first new-version sync detects
the foreign write, repairs it and advances the generation.

**Explicit recovery of an ambiguous old-version lock.**
`sherpa sync --recover-legacy-lock` is the only way past a
`possibly held by pre-upgrade sherpa` lock while its PID is alive. It is an
operator assertion that no old-version writer is running, so it requires
the process check first. It validates the lock path exactly as a normal
acquisition does (no symlink, regular file, single link, still the occupant
of the path), takes the kernel lock first and rewrites the file in place
while holding it — so two recoveries cannot both succeed at once, and a
lock a new-version process really holds is never broken. If the assertion
is wrong and an old sync is in fact running, both write the index; the next
new-version sync after it finishes repairs the result. A quiet (hook) sync
that meets this state prints one line — PID only, no paths — instead of
failing silently, because otherwise the index would go stale unnoticed.
Automatic age-based takeover is deliberately not restored.

Best-effort guards, not guarantees: a new writer refreshes its lock file's
mtime while working so the old 600 s age rule does not evict it.

### Measured cost (EVAL_LOG 2026-12-20 has the full tables)

Same machine, base `2482ec7` vs branch. Cold indexing: unchanged within
noise (57.9k → 62.1k LOC/s at 2,000 modules). Retrieval gate and the paired
expansion ON/OFF runs: identical on both revisions (hybrid 0.974 / 0.869).

**No-op and one-file sync regressed.** At 2,000 modules (17k symbols / 28k
edges):

| Measurement | base | branch | delta |
|---|---|---|---|
| implementer, logged run | 0.441 s | 0.545 s | +0.10 s (+24 %) |
| implementer, two earlier repeats | 0.411 s / 0.442 s | 0.584 s / 0.581 s | +42 % / +31 % |
| **independent Verifier, 3 repeats (representative)** | 0.405 s | 0.540 s | **+0.135 s (about +33 %)** |

The representative figure is the independent one, **about +33 %**; the
implementer's logged base run (0.441 s) was a slow run and its +24 % sits at
the favourable end. All original measurements are kept.

Attribution is partial. The largest identified part is hashing the stored
graph for the foreign-write check (0.049 s measured, `graph_verify_seconds`).
The rest — roughly 0.05–0.09 s — was **not** separately measured and is not
all hashing: it includes canonicalising and hashing the newly computed
graph, plus per-sync work this change added (listing known blobs, probing
for chunkless blobs, comparing the stored file map, reading the publication
record). One optimisation was applied (the JSON encoder runs per batch, not
per row; the first measurement was +0.19 s).

**Owner decision (2026-12-20):** the regression is accepted for issue #8 in
favour of correctness. Foreign-write detection is not to be weakened.
Performance optimisation is deferred to a separate follow-up issue.
**Large-repository scalability remains unverified**: the cost grows with
graph size and nothing here was measured at grafana scale (where a no-op
sync took 7.52 s before this change).

The publish transaction — the only window in which a sync holds the write
lock — took 0.18 s cold at 2,000 modules (max 0.58 s under a concurrent
reader).

### Failing-first evidence (corrected after independent review)

The 99 tests of the first test commit, run against an export of `2482ec7`:

| Outcome on base | Tests | What it shows |
|---|---|---|
| fail on a behavioural assertion that reproduces a listed defect | 20 | the defect exists on base (partial publication after a fault or SIGKILL, unpinned HEAD, lock taken from a live holder, unsafe release, killed holder still blocking, reader open blocked by a writer, readers mixing generations, `expand()` serving deactivated code, stale small-index weight) |
| fail on an assertion about reporting or metadata that base does not have | 6 | new behaviour is absent (generation, publication record, holder and legacy wording in lock messages, status writers line, `stale` flag) — not a defect reproduction |
| fail because a new API does not exist on base | 46 | nothing about base behaviour: all of `test_staging_isolation.py` (5) and `test_migration.py` (13 of 14), 13 of `test_transactions.py`, 10 of `test_lock.py`, 4 of `test_sync_atomicity.py`, 1 of `test_reader_snapshot.py` |
| blocked (error before the test body ran) | 23 | nothing about base behaviour: `test_embed_concurrency.py` (17, import error at collection) and `test_usage_drops.py` (6, fixture error) |
| pass (preserved invariants) | 4 | two lock mutual-exclusion tests, self-committing mutators, non-empty blob has a chunk |

So staging isolation, migration/repair, embedding exclusion and usage drops
are **not** shown red-for-the-right-reason by the base run; the earlier
wording ("reproduced by failing-first tests") overstated it. Their evidence
is elsewhere: the independent Verifier's mutation run (11 of 12 mutants
killed, the survivor a redundant check) and its attacks with the real base
code. The old lock's stale-break race (two contenders both winning) is not
reproduced by any red test. The 18 legacy-lock tests added in remediation
(`tests/test_lock_legacy.py`) fail to import on the pre-remediation head
`d3297dd` (new API); the behaviour they fix was reproduced there by the
Verifier (30 s timeout, "nothing to delete", silent hook failure).

### Open follow-ups from the remediation Verifier (nonblocking)

The Verifier run on `a68ef15` returned PASS
(`verification/issue-8-remediation-report.md`) with four Low findings.
None affects exclusion, atomic publication or path safety. Findings 1–3 are
not fixed in #8 and are recorded here for a follow-up; finding 4 is the
documentation gap closed in upgrade step 4 above.

1. **Concurrent probers can misreport an ambiguous old-version lock as a
   confirmed holder.** In `gitlayer/lock.py` `_attempt`, every probe takes
   the real `flock` before reading the content, so a second prober that
   collides with the first sees `EWOULDBLOCK` and concludes a kernel holder
   exists; a quiet sync that then times out is silent. Measured in a
   phase-locked harness: 17–18 of 600 timeouts with 2 processes, 21–26 %
   with 16; `lock_state` returned `held` for about 58 % of probes with 6
   concurrent probers; 0 of 12 with six real pairs of
   `sherpa sync --quiet`. Suggested remedy: classify by content on
   `EWOULDBLOCK`, or probe without the exclusive lock.
2. **A lock file whose digits are not a valid PID crashes `sync`, `init`,
   `status` and `--recover-legacy-lock`** (`OverflowError` for
   `2147483648`, `ValueError` for `²`). Fails closed and leaves the file
   untouched, but only deleting the file by hand clears it. No sherpa
   version writes such content. Suggested remedy: treat an unparseable or
   out-of-range PID as "no such process".
3. **A bare-PID file at `index.db.embed.lock` hangs a foreground sync
   forever** (`retrieve/warm.py`, `FileLock(..., timeout=None)`, no
   `recover_legacy`), and `--recover-legacy-lock` does not reach it. No old
   version ever created that file; hook syncs skip instead of waiting.
   Until fixed: after the process check, delete that file by hand.
4. **Upgrade step 4 did not cover "no index" together with a "possibly
   held" lock**, nor say that `sherpa init` is needed after the recovery.
   Documented above; no code change.

### Limitations

- A lock file from an old version whose PID is alive blocks every sync
  until that process exits or an operator runs
  `sherpa sync --recover-legacy-lock`. This is deliberate (no age-based
  takeover); hooks report it in one line rather than failing silently.
- POSIX only. Where `fcntl` is missing, `sherpa init` / `sync` fail with an
  "unsupported platform" error instead of running unlocked (O6).
- Local filesystems only; `flock` and WAL are unreliable on network mounts.
- A sync indexes the commit it resolved at start. If HEAD moves meanwhile
  the index is one sync behind, and says so (O8).
- Previously published, now-inactive blobs still contribute to BM25
  statistics (pre-existing; ranking work is #12). #8 does not make this
  worse — nothing unpublished ever enters the corpus — and does not fix it,
  so incremental and rebuilt indexes can still score differently.
- A cold publication moves the whole corpus in one write transaction (see
  measurements); other writers wait for it.
- `.sherpaignore` is read from the working tree, not the pinned commit
  (#13/#19).

### Coordination

- **#11** (path/language identity): `staged_blobs.path` / `staged_chunks`
  mirror the path-bearing shape of `chunks`; staging reuse requires an
  identical path and language. If #11 changes chunk identity, the staging
  tables and `publish_staged` change with it.
- **#13** (ignore/working-tree): sync now walks one pinned tree
  (`resolve_head` / `tree_blobs`); any working-tree source must feed the
  same single publish transaction.

### Owner decisions (2026-12; option (a) for each)

O1 additive staging tables · O2 ranking change deferred to #12 · O3
active-only `expand()` with a distinct stale response · O4 measure first,
owner reviews regressions · O5 hooks skip, completion by the next eligible
pass, never mix embedding identities · O6 POSIX only · O7 mixed versions
unsupported, quiescent upgrade/rollback · O8 pin the resolved commit and
report freshness · O9 drop usage rows when busy, with a privacy-preserving
diagnostic.
