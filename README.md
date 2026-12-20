# codesherpa

**A git-native, self-updating structural memory for your codebase.** Index
once, stay fresh forever, and let any LLM agent retrieve exactly the code
context it needs over MCP — function-level chunks under a token budget
instead of grep-and-read-the-whole-file.

[![CI](https://github.com/farhankhwaja/codesherpa/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/farhankhwaja/codesherpa/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
<!-- TODO after PyPI publish: [![PyPI](https://img.shields.io/pypi/v/codesherpa)](https://pypi.org/project/codesherpa/) -->

**Benchmarks with receipts:** see [EVAL_LOG.md](EVAL_LOG.md) — including the target we missed.

- Package & imports: **`codesherpa`** (PyPI release imminent — until then, install from GitHub)
- Command line & MCP server: **`sherpa`** · index lives in `.sherpa/`

## Quickstart

```bash
pip install git+https://github.com/farhankhwaja/codesherpa   # pip install codesherpa once on PyPI
sherpa init                       # in your repo: hooks + first index + embeddings
claude mcp add sherpa -- python -m codesherpa.mcp_server "$PWD"
sherpa gain                       # after your first queries: what sherpa served & saved
```

That's it. `init` installs `post-commit`/`post-checkout`/`post-merge`/
`post-rewrite` hooks that run `sherpa sync --quiet`, so the index follows
your HEAD automatically. First run downloads the embedding model (~0.5 GB,
one-time) to `~/.cache/sherpa/` and prints progress; after that everything
is fully local and offline. Try it from the shell with
`sherpa search "where is the retry logic for http requests"`.

## Why

Agents burn most of their context window navigating: grepping, opening whole
files, re-reading. sherpa gives them seven MCP tools that answer
*structurally*:

| tool | what it answers |
|---|---|
| `search_code(query, budget_tokens)` | hybrid lexical+semantic+symbol search, packed to a token budget |
| `get_definition(symbol)` | jump to a definition with signature + breadcrumb |
| `get_callers(symbol)` / `get_references(symbol)` | ranked callers / references (same-package first) |
| `get_recent_changes(since)` | commits + **symbol-level** diffs since a ref or ISO date |
| `expand(expand_id)` | full body of any compact result, on demand |
| `index_status()` | freshness, counts, warming state |

**The core idea:** every index entry is keyed by **git blob hash**. Blobs
are content-addressed, so branch switches, pulls, and rebases cost almost
nothing — only genuinely new blobs are parsed, chunked, and embedded. An
incremental index is *provably* identical to a from-scratch rebuild (the
"Golden Test" — property-tested on synthetic histories and replayed over
real Flask history).

## How it works

```
                 ┌──────────────────────────────┐
                 │       MCP server (stdio)     │  instant handshake; models
                 │ search · defs · callers ·    │  load lazily; never embeds
                 │ refs · recent · expand       │  at startup
                 └──────────────┬───────────────┘
                 ┌──────────────▼───────────────┐
                 │      Retrieval pipeline      │  router fast path <50 ms,
                 │ exact-symbol router ║ BM25 ∥ │  RRF fusion, cross-encoder
                 │ vector ∥ symbol → RRF → CE   │  rerank blended with the
                 │ rerank → 1-hop graph expand  │  dense ranking, budget-
                 │ → budget-aware packing       │  aware packing
                 └──────────────┬───────────────┘
      ┌──────────────┬──────────┴─────────┬──────────────┐
      │ FTS5 / BM25  │ vectors (sqlite-vec)│ symbol graph │  one SQLite file:
      └──────┬───────┴──────────┬─────────┴──────┬───────┘  .sherpa/index.db
             └──────────────────┼────────────────┘
                 ┌──────────────▼───────────────┐
                 │  cAST chunker (tree-sitter)  │  structure-aware chunks,
                 │ Py · TS · JS · TSX · Go ·    │  byte-exact, deterministic
                 │ proto                        │
                 └──────────────┬───────────────┘
                 ┌──────────────▼───────────────┐
                 │  git layer (blob-hash keyed) │  hooks + incremental sync
                 └──────────────────────────────┘
```

Chunking is [cAST](https://arxiv.org/abs/2506.15655) (split-then-merge over
the AST) with breadcrumb headers (`path :: Class :: def method(...)`;
Go methods carry their package-qualified receiver:
`path :: (pkg.Store) :: func (s *Store) Save(...)`). Protocol Buffers get
first-class chunks and symbols too (message/service/enum/rpc).
Embeddings: `nomic-embed-text-v1.5` (default; `all-MiniLM-L6-v2` is one
config line away and embeds ~30–40× faster at a small hybrid-recall cost).
Reranker: `ms-marco-MiniLM-L-6-v2` cross-encoder. Everything runs local,
CPU-only.

## Benchmarks (real numbers, no cherry-picking)

All numbers from `EVAL_LOG.md` (append-only), measured on an Apple M-series
CPU. Benchmarks were executed under this project's pre-rename name
(*repograph*); the code is identical.

**Retrieval quality** — 39-query gold set (incl. Go, vocabulary-mismatch,
and decoy queries) over a mixed Py+TS+Go fixture; file-level hits:

| method | recall@5 | MRR | p95 warm |
|---|---|---|---|
| **hybrid + rerank (sherpa)** | **0.974** | **0.869** | 211 ms |
| BM25 only | 0.744 | 0.611 | 0.3 ms |
| vector only | 0.795 | 0.714 | 30 ms |

**External repos** — hand-built gold sets, full pipeline:

| repo | queries | hybrid recall@5 | MRR | p95 |
|---|---|---|---|---|
| pallets/flask (38 kLOC) | 14 | 0.857 | 0.768 | 261 ms |
| a private React+Node app (29 kLOC) | 12 | 0.833 | 0.674 | 207 ms |

**Indexing** — parse+chunk+store ~150 kLOC/s; cold `init` incl. embeddings:
flask 231.5 s (616 chunks, 13 MB index), the React+Node app 73.7 s
(216 chunks, 5.9 MB). Warm re-sync with no new blobs: 18–44 ms (synthetic
bench corpus, EVAL_LOG Phase 1/2). Golden replay over flask's last 30
commits: incremental ≡ rebuild across all 7 projections.

**Agent A/B** (21 frozen tasks — debugging + feature-location — fresh
headless Claude Code session per task, with vs without sherpa; solution keys
frozen in advance; two rounds, the second after `search_code` went
compact-first): solve rate **with sherpa ≥ without in both rounds** (v1:
21/21 vs 19/21; v2: 20/21 vs 19/21 — the failures that flip between rounds
are run-to-run variance, reported as such). With sherpa: **39–69 % fewer
whole-file reads across both rounds (55–61 % in v2)**, 12–48 % fewer tool
calls (37–48 % in v2), and on the real app **52.7 % lower billed cost**
(v2). Honest miss: raw *token* usage per solved task
still did not drop ≥50 % (v2: −16 % on the small fixture, +1 % on the real
app; v1 was −70 %/+2 % before compact-first; negative = fewer tokens than
the no-sherpa baseline) — headless agents re-read the
growing context every turn, so cache reads dominate raw counts. Full
methodology and per-task data: `verification/ab/ab-results.md` (v1) and
`ab-results-v2.md` (v2).

## Measuring what sherpa saves

`sherpa gain` reports local usage analytics with a two-class measurement
design, because these are different kinds of numbers and mixing them is how
tools end up lying:

1. **Facts** — counted directly from recorded MCP tool calls: query counts
   per tool, router/dense/graph path split, latency (avg/p95), tokens
   actually served vs the budgets offered, expand rate.
2. **A counterfactual estimate** — "context avoided". A retrieval layer
   cannot directly measure "tokens saved": total token usage belongs to the
   *calling agent's* loop, where re-reading the growing conversation every
   turn dominates raw counts (that is exactly what our own A/B benchmark
   measured — see the honest miss above). What sherpa *can* state is the
   cheapest counterfactual: the exact formula is

   ```
   context_avoided ≈ Σ full_file_tokens(distinct files the served chunks came from)
                     − Σ tokens_actually_served
   ```

   i.e. what an agent without sherpa would have read (whole files) minus
   what sherpa returned (function-level chunks). File token sizes use the
   same ~4-chars/token estimate as budget accounting (blob size ÷ 4; no
   tokenizer dependency). This assumes the no-tool baseline would have read
   whole files rather than targeted greps/slices — a skilled agent using
   grep alone would likely fall somewhere between 'whole file' and 'just the
   chunk,' so treat this as an upper-bound estimate, not a typical case.
   Every rendering of this number — terminal and
   HTML — carries the word **estimated** next to it, by test-enforced rule.

Analytics are **local-only**: rows live in your repo's own
`.sherpa/index.db`, nothing is transmitted anywhere, and the recorded
values are privacy-preserving by construction — the sha256 of each query
(never the text), counts, and token sums; never code, never file paths.
Disable entirely with `analytics=False` in `RetrievalConfig`.
Recording is **best-effort**: a call made while the index is being written
is answered immediately and its usage row is dropped rather than delaying
the response. Drops are counted (a bare count — no query, path or code) and
`sherpa gain` then says the totals are a lower bound. A zero count does not
prove nothing was dropped, so treat every total as "at least". A usage row
is written after the response, so its file-size figures (the input to
"context avoided") can come from a newer index generation than the response
they describe.
`sherpa gain --html` writes a self-contained single-file report
(no network requests) you can screenshot or share.

## Honest limitations

- **Deep vocabulary-mismatch queries can still miss.** One gold query
  ("avoid asking the backend twice…" → a TTL cache class) is missed by every
  channel; docstring-weighted embedding variants didn't fix it without
  regressing other queries (DECISIONS.md D32).
- **The reranker is the CPU fallback.** BAAI/bge-reranker-v2-m3 scored
  +0.034 MRR but at 6.7 s p95 on CPU — 13× over our latency gate. We ship
  the MiniLM cross-encoder and will revisit on GPU/quantized runtimes.
- **Graph expansion is recall-neutral, not magic.** Measured Δrecall 0.000
  on flask and the React+Node app; MRR −0.054 on flask, +0.014 on the other.
  It stays on for the caller/callee context it attaches; flag to disable.
- **Token-frugality claim is nuanced.** See the A/B numbers above: fewer
  reads, lower cost, better solve rates — but no ≥50 % raw-token reduction
  in headless runs, even after the compact-first response change.
- **Indexing is bounded but not free.** Embedding memory is clamped
  (≤1024 tokens/text after a real 10 GB+ RSS incident with single-line JSONL
  data files — DECISIONS D38); cold init on a ~30–40 kLOC repo runs 1–4 min
  on CPU.

- **Indexing needs a POSIX system and a local filesystem.** `sherpa init`
  and `sherpa sync` serialize writers with `fcntl.flock`; on a platform
  without it (native Windows) they stop with an "unsupported platform" error
  instead of running unlocked. Use WSL there. `flock` and SQLite WAL are not
  reliable on network mounts.
- **Publication is atomic; freshness is not instant.** A sync publishes one
  commit in one transaction, and readers see the previous index until it
  commits. If `HEAD` moves while a sync runs, the index describes the commit
  the sync started from — `sherpa status` and `index_status` say `STALE` and
  name both commits until the next sync. Embeddings are filled in by a
  separate pass; until it finishes, results come from the lexical and symbol
  channels and the response says so.
- **Upgrade and downgrade with writers stopped.** Old and new versions must
  not write the same index at the same time. DECISIONS.md D53 has both
  procedures; when rolling back, run `sherpa status` *before* uninstalling.
  A lock file left by an older sherpa whose PID is still alive is never
  taken automatically: `sherpa status` shows it as "possibly held …
  (unconfirmed)", and once you have confirmed no old sherpa is running,
  `sherpa sync --recover-legacy-lock` takes it over. If the repository had
  no index yet, run `sherpa init` afterwards: the recovery sync builds the
  index but does not install the git hooks or update `.gitignore`.
- **No-op syncs are slower than before the atomic-publication change**
  (about +33 % at 17k symbols; accepted for correctness, see EVAL_LOG.md).
  Sync cost on very large repositories has not been re-measured.

## vs. other tools

Aider's repo-map ranks a *static summary* of the repo into the prompt —
great for one model loop, but it isn't queryable and re-ranks per prompt.
codebase-memory-mcp exposes a code index over MCP but rebuilds state rather
than keying it to git blobs, so branch switches and rebases re-pay indexing.
Unblocked is a closed SaaS with excellent context quality — sherpa is the
open, fully-local alternative: one SQLite file, no server, no code leaves
your machine. Headroom (context compression) is complementary — compress
what sherpa retrieves.

## Development

```bash
git clone https://github.com/farhankhwaja/codesherpa && cd codesherpa
python -m venv .venv && . .venv/bin/activate   # Python ≥ 3.12 (the tested version)
pip install -e ".[dev]"
python -m pytest -q          # full suite incl. golden + eval gates (~8 min, models download once)
```

Project governance: `CLAUDE.md` (spec), `DECISIONS.md` (every non-obvious
choice), `EVAL_LOG.md` (append-only benchmark record). See CONTRIBUTING.md.

## Roadmap

- Language connectors beyond Py/TS/JS/TSX/Go/proto (a language = one
  tree-sitter query file — Go landed exactly this way; see DECISIONS D43)
- bge-class rerankers on GPU/quantized runtimes (`TODO(upgrade)` markers)
- `sherpa bench` CLI wrapper; per-blob graph extraction cache
  (`TODO(upgrade)` in graph/index.py)
- Multi-ref tracking (index all local branches, not just HEAD)
- Re-measure the ≥50 % raw-token-reduction target on large-repo agent
  benchmarks (the miss on small/mid repos is recorded above)
- Optional `watchdog` fs-watcher for uncommitted edits

## License

Apache-2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE). Contributions are
accepted under Apache-2.0 with DCO sign-off (see CONTRIBUTING.md).
