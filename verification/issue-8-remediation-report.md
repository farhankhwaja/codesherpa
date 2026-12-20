# Issue #8 Remediation Verification Report — atomic index publication and safe sync locking

Verdict: **PASS** (local verification, macOS) — with three Low findings in the new legacy-lock code that the reviewer and owner should weigh, and two documentation gaps.
Date / commit verified: 2026-12-20 / `a68ef15` (branch `fix/issue-8-atomic-publication`, local only, not pushed), base `2482ec7` (`main`), previously verified head `d3297dd` (BLOCKED).

Sanitized for the repository: the local scratch directory path, a local
environment name and a reference to uncommitted handoff notes were replaced
with neutral descriptions. No result, measurement or finding was changed.

Every required check was run and passed in a supported environment that I
built myself. The previous blocker (no clean install) is cleared. No claim
about exclusion, atomic publication or path safety was falsified. The
findings below are corner cases: two are diagnostics that go wrong (a rare
race, and a crash on lock-file content no sherpa version writes), one is a
hang on a hand-made embed-lock file.

This PASS covers local verification only. It does not cover CI / Linux,
the independent (Codex) re-review, or a committed Verifier report — all of
which CLAUDE.md §3.3 still requires before merge.

## Environment actually used

- **Own fresh venv** (preferred over the implementer's fresh venv):
  `uv venv --python 3.12 <scratch>/v2/venv` then
  `uv pip install --python <venv>/bin/python -e "<scratch>/v2/head[dev]"`
  (network install from PyPI; `uv pip`, not plain `pip`). Editable install
  points at a `git archive a68ef15` export, not the main working tree.
- Python 3.12.13; `uv pip check`: "Checked 73 packages … All installed
  packages are compatible".
- transformers 5.16.1 (pin `>=5.16,<5.17`), mcp 1.30.0 (pin `>=1.2,<2`),
  tree-sitter 0.26.0 (pin `==0.26.0`), tree-sitter-language-pack 1.12.2
  (pin `==1.12.2`), torch 2.16.0, sentence-transformers 6.3.0,
  sqlite-vec 0.1.9, pygit2 1.21.0, numpy 2.5.5, tokenizers 0.23.3,
  huggingface-hub 1.33.0, pytest 9.2.0, hypothesis 6.177.1.
- `pyproject.toml` is byte-identical at `a68ef15` and `2482ec7` (`cmp`).
- The implementer's fresh venv was also checked: Python 3.12.13, `uv pip check` clean, and its
  `uv pip freeze` differs from my venv only in the editable path. It is a
  supported environment; I did not use it for the results below.
- Trees: `git archive` exports of `a68ef15` (head), `d3297dd` (pre) and
  `2482ec7` (base). `codesherpa.__file__` was printed or asserted in every
  run that used a non-editable tree.
- The old `.venv` (transformers 5.13.0) was not used.
- macOS Darwin 25.5.0, Apple Silicon. Model weights were loaded through
  Hugging Face / sentence-transformers as the suite and eval normally do.
  `gh pr view 21` and `gh pr list` were the only GitHub calls (read-only).

## Criteria

| # | Criterion | Result | Evidence |
|---|---|---|---|
| 1 | Clean install in a fresh venv | PASS | 73 packages, `uv pip check` clean, pins satisfied (above) |
| 2 | `python -m pytest -x -q -rs` | PASS | 499 collected (`--collect-only -q`), 499 passed, 0 skipped, exit 0 |
| 3 | `python -m pytest tests/test_golden.py -q` | PASS | 1 passed, exit 0 |
| 4 | `GOLDEN_DEEP=1 python -m pytest tests/test_golden.py -q` | PASS | 1 passed, exit 0 |
| 5 | `python -m pytest tests/test_golden_embeddings.py -q` | PASS | 2 passed, exit 0 |
| 6 | Eval gate, `--mode all`, fresh fixture copy without `.sherpa` | PASS | hybrid 0.974 / 0.869 (p50 154.9, p95 162.5 ms), bm25 0.744 / 0.611, vector 0.795 / 0.714, same miss lists as EVAL_LOG, `GATE: PASS`, exit 0 |
| 7 | Protected paths unchanged vs `2482ec7` | PASS | `git diff --stat 2482ec7 a68ef15 -- codesherpa/contracts eval .github pyproject.toml CLAUDE.md AGENTS.md`: empty |
| 8 | `tests/` only additions vs base; only `tests/test_lock_legacy.py` added vs `d3297dd` | PASS | `--name-status`: 11 files, all `A`; vs `d3297dd`: `A tests/test_lock_legacy.py` only |
| 9 | EVAL_LOG append-only | PASS | `git diff --numstat d3297dd a68ef15 -- EVAL_LOG.md`: 100 added, 0 removed; new entry is lines 522–620, the end of the file |
| 10 | Legacy-lock claims (3a) | PASS with findings 1–3 | below |
| 11 | Rollback / upgrade procedure (3b) | PASS with finding 4 | below |
| 12 | Documentation honesty (3c) | PASS with finding 5 | below |
| 13 | Original seven claims not regressed (4) | PASS | below |
| 14 | New test file is not weak (5) | PASS | 20 of 23 mutants killed; survivors explained |
| 15 | Standing attack: `sherpa init` on this repository, peak RSS < 6 GB, embedding 100 % | PASS with caveat | 1015/1015 chunks (100 %), maximum resident set size 4,105,109,504 bytes (4.11 GB), 213.6 s. Run on a `git archive a68ef15` export committed into a scratch repository, because `git clone` was denied by the permission system; 206 files, 47 of them `.jsonl` |

A first full-suite run failed at `tests/test_cli.py::test_console_script_help_runs`
because I had not put the venv's `bin` on `PATH`. That was my invocation
error; with the venv activated the suite is green.

## Claims checked

### 3a. Legacy lock

- **Refused however old, no age rule.** Held. No mtime or age logic exists in
  acquisition (`lock.py`: the only mtime use is `touch()`, a write). A bare
  `1` lock file aged 8 days was refused by `sync`, `init` and `status`, and
  was byte-, mtime- and inode-identical afterwards.
- **Diagnostic distinguishes unconfirmed from kernel-confirmed.** Held when
  there is one acquirer; see finding 1 for concurrent acquirers.
- **Dead PID taken over automatically.** Held for every real PID (dead child
  PID, `0`, negative, `4194304`, `2147483647`). See finding 2 for digit
  strings that are not a valid PID.
- **Recovery validates the path.** Held. With `--recover-legacy-lock`, in
  foreground and `--quiet`: symlink, dangling symlink, hard link, FIFO and
  directory at `.sherpa/index.db.lock` all exit 1 with `LockPathError`; the
  victim file was identical each time (inode, mtime, size, sha), the dangling
  target was not created, the FIFO did not hang.
- **Recovery never breaks a kernel-held lock; competing recoveries are
  serialized.** Held. 24 processes racing recovery on one legacy file, six
  runs: 24 acquired, exactly 1 recovered, 0 overlaps each time. Then 12
  recovery processes plus 6 normal acquirers for 150 rounds each while a
  planter re-created a bare-PID file with `O_CREAT|O_EXCL` 1,552 times:
  1,800 recovery acquisitions, 1,552 recoveries, **0 overlaps** on the
  `O_EXCL` sentinel, and the lock file always named its holder.
- **`sherpa status` never modifies an ambiguous legacy file.** Held. After
  120,000 concurrent `lock_state` probes from 6 processes the content was
  still `1`.
- **Finding-2 reproduction from the previous report**
  (`printf 1 > .sherpa/index.db.lock`):
  - Foreground `sherpa sync --no-embed`: exit 1 after 30.09 s with
    "the lock file was written by a pre-upgrade sherpa (pid 1). A process
    with that PID is running, but no kernel lock is held, so it cannot be
    confirmed to be that writer … This is NOT a confirmed live writer … run
    `sherpa sync --recover-legacy-lock` once". No "nothing to delete".
  - `sherpa sync --quiet --no-embed`: exit 1 after 30.07 s, stdout empty,
    stderr exactly one line: "sherpa sync: index NOT updated — a lock file
    from a pre-upgrade sherpa (pid 1, unconfirmed) is in the way. If no
    old-version sherpa is running for this repository, run `sherpa sync
    --recover-legacy-lock` once." No `/`, no repository directory name, no
    user name, no `index.db` in that line.
  - `sherpa sync --no-embed --recover-legacy-lock`: exit 0, prints "took over
    a lock file left by a pre-upgrade sherpa", index built, lock file gone.
- Other contents: `1\n`, padded `1`, CRLF, leading zeros and Arabic-Indic
  digits of a live PID are treated as legacy (refused). Own PID, empty file,
  `<pid> garbage`, `+<pid>`, binary, and a v2-format file with no kernel lock
  are treated as abandoned and taken over.

### 3b. Rollback and upgrade (D53), walked with real commands

Old version = export of `2482ec7` on `PYTHONPATH`, asserted per call.

- Killed new-version writer (SIGKILL while holding both locks) leaves
  `index.db.lock` and `index.db.embed.lock`.
  - Step 3 skipped: old `sherpa sync` fails after 30.12 s with a `LockTimeout`
    traceback, as D53 says.
  - Step 3 followed: new `sherpa status` prints
    `writers:    sync lock free · embed lock free` and both files are gone;
    old `sherpa sync` then succeeds.
  - Step 7 (delete by hand): works.
- Missing index with an existing `.sherpa/`: new `sherpa status` exits 1 with
  "no index found" plus the writers line; a bare-PID file is reported
  "possibly held … (unconfirmed)" and left untouched; abandoned v2 files are
  reported `free` and removed. With no `.sherpa/` at all, no writers line and
  nothing created.
- Upgrade with an abandoned bare-PID lock: status shows "possibly held",
  `sherpa sync --recover-legacy-lock` succeeds, status then shows both free.
- "An old-version embedding pass holds no lock of any kind": true of base.
  `FileLock` is used once in `2482ec7`, at `codesherpa/gitlayer/sync.py:73`;
  `_embed_pass` in base `cli.py` takes none.
- Upgrade/downgrade data safety re-run: `attack_d.py` with N=12,
  `TOTAL FAILS: 0`. No base-code kill landed in this short run
  (`base kills: 0`); the killed-new-version-sync phase did exercise staged
  leftovers (46–48 staged blobs) followed by a base sync and a new sync.
- One gap: finding 4.

### 3c. Documentation honesty

- (i) +33 % is stated as the representative figure in D53, EVAL_LOG and
  README; the +24 % / +31 % / +42 % implementer figures are all still
  present; attribution is stated as partial (0.049 s measured, the rest
  "not separately measured"). Accurate.
- (ii) 150 ms is described as the SQLite busy timeout, not an end-to-end
  bound, in D53, EVAL_LOG and `codesherpa/gain.py`; 177 ms and 184–199 ms are
  quoted. Accurate.
- (iii) Usage rows spanning generations: stated in D53, EVAL_LOG, README and
  the `record_call` docstring. Accurate.
- (iv) 20 / 6 / 46 / 23 / 4: **exact.** I re-ran the 99 original tests on a
  base export in the supported environment: 72 failed, 23 blocked (17 in
  `test_embed_concurrency.py` by a collection ImportError, 6 fixture errors
  in `test_usage_drops.py`), 4 passed — the same tally as
  the implementer's recorded base run (local handoff notes, not committed). Of the 72: 45 end in
  `AttributeError` / `ImportError` plus 1 `no such table: staged_chunks`
  = 46, split 5 / 13 / 13 / 10 / 4 / 1 by file exactly as D53 lists. Of the
  other 26, 6 assert on reporting or metadata base lacks (holder wording,
  `pre-upgrade` wording, writers line, `stale` key, generation, publication
  record) and 20 fail on behaviour (6 lock, 7 reader snapshot, 6 sync
  atomicity, 1 reader-open-blocked-by-writer). The categories are fair.
- "The 18 legacy-lock tests fail to import on `d3297dd`": true
  (`ImportError: cannot import name 'LegacyLockTimeout'`; file collects 18).
- PROGRESS.md: says "not pushed; no PR exists" and retracts the earlier
  "PR open" line. `gh pr list --state all --head fix/issue-8-atomic-publication`
  returns `[]`. PR #21: `state MERGED`, `mergedAt 2026-12-20T02:10:01Z`,
  merge commit `2482ec7`, check `test` = `SUCCESS` — as PROGRESS.md states.
  "CI never run on this branch" and "no Verifier report committed under
  `verification/`" are consistent with what I can see.

### 4. Regression of the original seven claims

`git diff d3297dd a68ef15 -- codesherpa/` touches four files: `lock.py`
(legacy classification, recovery, messages), `cli.py` (flag, quiet line,
writers line without an index), `sync.py` (parameter pass-through, a named
timeout constant with the same 30 s value, a notice) and `gain.py`
(comments and docstring only). Publication, snapshot, staging, generation
and embedding code are untouched.

- SIGKILL attack (`attack_b.py`, 50 iterations): 6 kills before publication,
  2 after, 42 completed, `FAILS 0`.
- Multi-process concurrency (`attack_e.py`, 20 s; 3 writers, 2 embedders,
  2 readers): 268 syncs, 0 writer or embedder errors, 5,705 snapshot reads
  across 9 generations with 0 inconsistencies; afterwards
  `PRAGMA integrity_check` ok, staging empty, both locks free. Final state
  equals a rebuild in every golden component except embeddings, which my
  rebuild database never had an embedding pass for — an artefact of the
  harness, not a difference in the index.

### 5. Cheating hunt

1. Tests: additions only; no `skip` / `xfail`; no existing test edited.
2. `grep -rn "mock\|Mock\|monkeypatch" codesherpa/` and
   `grep -rn "miniproject\|fixtures" codesherpa/`: no matches.
3. Sleeps in `tests/test_lock_legacy.py`: `time.sleep(0.01)` inside the
   critical section (to widen an overlap window) and `acquired.wait(0.5)` as
   a negative check. Neither stands in for synchronisation. The competing
   recovery test uses 8 threads in one process; I covered processes
   separately (3a).
4. Mutation run, 23 mutants of `lock.py` / `cli.py` / `sync.py` against
   `tests/test_lock_legacy.py` + `tests/test_lock.py`: **20 killed**,
   including recovery skipping the flock, `recover_legacy` ignored, automatic
   takeover, a 600 s and a 1-day age rule, quiet diagnostic dropped, quiet
   diagnostic carrying the path, `lock_state` modifying the file, dead PID
   blocking, flag not passed through. Survivors:
   - a 30-day age rule (the test's oldest file is 7 days; an unbounded "never"
     cannot be exhausted by a test);
   - removing the first link-count check for recovery (the post-lock check
     catches the same case; with both removed the test fails) — redundant
     check, as last time;
   - removing the own-PID exemption in `_legacy_holder` (no test covers a
     lock file naming the current process).
5. Commits: six, all authored and signed off by the repository owner's
   identity; no co-author trailer.

## Exploratory attack

Lock-file content fuzzing (22 contents × normal / status / recovery),
process-level recovery races, concurrent probing of an ambiguous lock, and a
legacy-looking file at the embed-lock path. Results are in 3a and findings
1–3. The standing memory attack is criterion 15.

## Findings

None is FAIL-level: exclusion, publication atomicity and path safety held in
every run. Findings 1–3 are defects in the remediation's diagnostics and
robustness that I recommend fixing; whether before merge is for the reviewer
and owner.

1. **Low — two processes probing an ambiguous legacy lock at once can
   misreport it as a confirmed live holder, and a quiet sync is then
   silent.**
   Evidence: `codesherpa/gitlayer/lock.py`, `_attempt`: every probe takes the
   real `flock` before reading the content, and the `EWOULDBLOCK` branch sets
   `self._legacy_pid = None  # kernel-confirmed holder`. A second prober that
   collides with the first therefore concludes a kernel holder exists.
   Reproduce: `python <scratch>/v2/scripts/recover_race.py main <dir> 0 2 300 noplant`
   (2 normal acquirers, bare live PID in the file, nobody ever holds the
   lock): 17 and 18 of 600 timeouts were plain `LockTimeout` ("confirmed: a
   running sherpa process holds the kernel lock … there is nothing to
   delete") instead of `LegacyLockTimeout`; 44 of 900 with 3 processes, 105
   of 1,200 with 4, 21–26 % with 16. `python <scratch>/v2/scripts/state_race.py <dir>/index.db.lock`:
   with 6 concurrent probers `lock_state` returned `held` for about 58 % of
   120,000 probes of a file containing `1`.
   Calibration: my harness starts the contenders together, which
   phase-locks their 50 ms polls. Six pairs of real
   `sherpa sync --quiet` processes with the 30 s timeout all printed the
   correct line (0 of 12 silent). In normal use I expect this to be rare.
   Consequence when it happens: the same wrong advice and silent hook failure
   that the remediation removed. No file is modified and exclusion is not
   affected.
   Remedy (implementer's choice): on `EWOULDBLOCK`, classify by content
   (bare digits = still ambiguous) or probe without the exclusive lock.

2. **Low — a lock file whose digits are not a valid PID crashes `sync`,
   `init`, `status` and `--recover-legacy-lock` with a traceback.**
   Evidence: `lock.py`, `_legacy_holder` uses `content.isdigit()` then
   `int(content)`, and `_pid_alive` catches only `OSError`.
   Reproduce: `printf 2147483648 > .sherpa/index.db.lock; sherpa status` →
   `OverflowError: signed integer is greater than maximum`;
   `printf 99999999999999999999 > …` → `OverflowError: Python int too large
   to convert to C long`; a file containing `²` → `ValueError: invalid
   literal for int()`. Same for `sherpa sync`, `sherpa sync --quiet` (24–26
   lines of traceback, exit 1) and `sherpa sync --recover-legacy-lock`.
   Consequence: fails closed, file untouched, but the only way out is
   deleting the file by hand and no message says so. No sherpa version writes
   such content, so this needs a corrupt or planted file. The same code was
   in `d3297dd`; I did not test it then.
   Remedy: treat an unparseable or out-of-range PID as "no such process".

3. **Low — a bare-PID file at the embed-lock path hangs a foreground sync
   forever, and the recovery flag does not reach it.**
   Evidence: `codesherpa/retrieve/warm.py:286`
   `FileLock(lock_path, timeout=None)` with no `recover_legacy`.
   Reproduce: `printf 1 > .sherpa/index.db.embed.lock; sherpa sync` → prints
   "embedding 39 chunks" and never returns (killed by a 25 s alarm);
   `sherpa status` reports "embed lock possibly held by pre-upgrade sherpa
   pid 1", which D53 tells the operator to clear with
   `sherpa sync --recover-legacy-lock` — that hangs the same way.
   Consequence: no old version ever created an embed lock, so only a
   hand-made file reaches this. Hook syncs use `try_acquire` and skip.

4. **Low (documentation) — D53 upgrade step 4 is ambiguous when there is no
   index and a "possibly held" lock at once.**
   Following the "`no index found`: run `sherpa init`" bullet gives a 30 s
   wait and a `LegacyLockTimeout` whose text points to
   `sherpa sync --recover-legacy-lock`. That command then builds the index
   but installs no hooks and does not update `.gitignore` (observed: 0 hooks
   afterwards; 4 after a following `sherpa init`). D53 does not say to run
   `sherpa init` after the recovery in this case.

5. **Info — PROGRESS.md is 161 lines** against the "under ~150" guideline in
   CLAUDE.md §12.

6. **Info — hooks wait the full 30 s on an ambiguous legacy lock.** Every
   git operation that fires a hook blocks for 30 s until the operator runs
   the recovery. The state is known on the first attempt; the wait only
   helps if a real old-version sync is about to finish. Design choice, noted
   for the owner.

7. **Info — `LockPathError` under `--quiet` prints the full lock path.** The
   no-path property applies to the legacy line only. Same behaviour as
   `d3297dd`.

8. **Info (not reproduced) — an old-version writer between its `O_EXCL`
   create and its PID write presents an empty lock file,** which the new
   version treats as abandoned. Microsecond window, mixed-version operation
   is declared unsupported, and I did not reproduce it with real base code.

## Not verified

- Linux and CI: no run exists for this branch.
- Network filesystems; a grafana-scale repository (sync cost, lock hold
  times).
- Real-model embedding under writer contention (attack E used a stub
  encoder).
- The base-vs-branch timing tables were not re-measured in the supported
  environment (I re-measured them on `d3297dd` only, in the old venv).
- The standing attack ran on an export of the tree, not a literal clone.
- The independent (Codex) re-review of `a68ef15`.

## Commands run (real results)

`$S` is the Verifier's private scratch directory (path omitted), venv `bin` first on `PATH`, cwd `$S/v2/head` unless stated.

| Command | Result |
|---|---|
| `uv venv --python 3.12 $S/v2/venv` + `uv pip install --python $S/v2/venv/bin/python -e "$S/v2/head[dev]"` | installed, 73 packages |
| `uv pip check --python $S/v2/venv/bin/python` | All installed packages are compatible |
| `cmp $S/v2/head/pyproject.toml $S/v2/base/pyproject.toml` | identical |
| `python -m pytest --collect-only -q` | 499 |
| `python -m pytest -x -q -rs` | 499 passed, exit 0 |
| `python -m pytest tests/test_golden.py -q` | 1 passed |
| `GOLDEN_DEEP=1 python -m pytest tests/test_golden.py -q` | 1 passed |
| `python -m pytest tests/test_golden_embeddings.py -q` | 2 passed |
| `python eval/run_eval.py --repo $S/v2/fx --retriever codesherpa.retrieve:build_eval_retriever --mode all` | `GATE: PASS`, exit 0 |
| `git diff --name-status 2482ec7 a68ef15` / `d3297dd a68ef15` | 29 files, tests all `A` / 9 files, one test `A` |
| `git diff --numstat d3297dd a68ef15 -- EVAL_LOG.md` | `100 0` |
| base export + 99 original tests, `--continue-on-collection-errors` | 72 failed, 7 error lines (23 tests), 4 passed |
| `python $S/v2/scripts/edge.py $S/v2/work` | findings 2; other contents as in 3a |
| `$S/v2/scripts/cli_attack.sh $S/v2/work/cli $S/v2/fx` | 3a results; findings 2, 3, 7 |
| `python $S/v2/scripts/recover_race.py main … 24 0 1 noplant` ×6; `… 12 6 150 plant` | 0 overlaps |
| `python $S/v2/scripts/recover_race.py main … 0 {2,3,4,16} … noplant`; `state_race.py` | finding 1 |
| `$S/v2/scripts/rollback.sh $S/v2/work/rb $S/v2/fx $S/v2/base` + missing-index rerun | 3b results; finding 4 |
| `TREE=$S/v2/head python $S/scripts/attack_b.py $S/v2/work/ab 50 4321` | 8 kills, `FAILS 0` |
| `S=$S/v2b python $S/scripts/attack_d.py $S/v2/work/ad 12 5` | `base kills: 0 TOTAL FAILS: 0` |
| `python $S/scripts/attack_e.py {setup,writer,embedder,reader} …` (20 s) | 0 errors, 0 bad reads |
| `python $S/v2/scripts/mutate2.py` | 20 of 23 mutants killed |
| `/usr/bin/time -l sherpa init` in `$S/v2/selfrepo` | 1015/1015, 4.11 GB peak RSS, exit 0 |
| `gh pr view 21 --json state,mergedAt,statusCheckRollup,mergeCommit` | MERGED, `test` SUCCESS |
| `gh pr list --state all --head fix/issue-8-atomic-publication` | `[]` |

Nothing in the repository, the verified branch or the verifier worktree was
modified apart from this report file. Nothing was committed or pushed. No
paid or provider call was made.
