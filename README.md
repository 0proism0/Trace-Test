# tbs — Trace-Based Test Selector

Run only the tests affected by a code change, with a safety instrument that
proves it doesn't silently skip failing tests.

**Kill switch:** if anything seems wrong, just run `pytest`. `tbs` only ever
*selects* tests; when in doubt it falls back to a full run.

## How it works

1. **Record** — `tbs record` runs your suite with per-test coverage and stores
   traces (files/lines/symbols each test executes + files it reads) in
   `.tbs/traces.db` (SQLite; Postgres optional via `TBS_PG_DSN`).
2. **Select** — `tbs select base..head` computes a semantic diff of the change
   (AST symbol-level, not just text) and intersects it with traces.
   Comment-only changes select nothing. Config-file changes select only the
   tests recorded reading them.
3. **Run** — `tbs run base..head` executes exactly the selected tests.

Safety rules widen selection whenever information is missing (deletions,
renames, import-time code, stale traces, environment changes). A sample of
skipped tests runs anyway as **canaries**.

## Quick start

```bash
pip install -e ".[dev]"
cd your-project
tbs record                      # once, on main (re-run after merges)
tbs select main..my-branch      # what would run?
tbs select main..my-branch --explain   # ...and why
tbs run main..my-branch         # run just those
tbs run main                    # uncommitted changes (working tree)
tbs run                         # uncommitted changes vs HEAD
```

## More commands

```bash
tbs record --repeat 5     # union traces + stability measurement
tbs record --delta        # incremental: re-record only affected tests
tbs record --shard 1/4    # record one of four shards (publishes only when complete)
tbs record --stream       # streaming ingestion, bounded memory
tbs record --pytest-args="-n 4"   # parallel recording (pytest-xdist)

tbs audit main..branch    # full run vs selection: record false skips
tbs stats                 # risk bound, flaky quarantine, trace volatility
tbs replay                # re-run current policy over audited history
tbs train                 # train the shadow-mode failure predictor
tbs predict main..branch  # shadow-mode ML ranking (never decides)
tbs prune --keep 10       # history retention
tbs select --lazy main..branch  # select via SQL indexes (no snapshot JSON)
```

## Validation

- **149+ tests** including a planted-regression gate (15 branches + 40
  mutations; zero misses).
- **Flask 3.1.3** (490 tests): 91–95% selection savings, zero misses after
  post-mortem 0001.
- 8000-test synthetic repo: selection ~0.1–0.4 s even 95 commits deep,
  store ~1 MB/snapshot.
- `scripts/certify.py` produces a measured acceptance report (selection
  latency, lazy/eager parity, backup/restore identity, retry idempotency).

## Documentation

- [docs/INDEX.md](docs/INDEX.md) — full documentation index
- [PLAN.md](PLAN.md) — original research plan
- [AGENTS.md](AGENTS.md) — build/test conventions and hard-won lessons
- [CHANGELOG.md](CHANGELOG.md)

## What it is not

- Not a test runner: it orchestrates pytest, it doesn't replace it.
- Not ML-decided skipping: the model only ranks (shadow mode).
- Not yet TB-certified: protocol components exist; real TB certification
  requires a real TB environment.
