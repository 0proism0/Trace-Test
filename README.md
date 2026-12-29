# tbs — Trace-Based Test Selector

Run only the tests affected by a code change, with a safety instrument that
proves it doesn't silently skip failing tests.

**Kill switch:** run `TBS_DISABLE=1 tbs run` or just run `pytest`. `tbs`
only ever *selects* tests; when in doubt it falls back to a full run.

## How it works

1. **Record** — `tbs record` runs your suite with per-test coverage and stores
   traces (files/lines/symbols each test executes + files it reads) in
   `.tbs/traces.db` (SQLite). PostgreSQL is an experimental direct-store
   prototype, not a CLI-compatible backend; `TBS_PG_DSN` currently fails fast.
2. **Select** — `tbs select base..head` computes a semantic diff of the change
   (AST symbol-level, not just text) and intersects it with traces.
   Comment-only changes select nothing. Config changes select recorded readers;
   missing dependency evidence, collection changes, and conftest changes fail open.
3. **Run** — `tbs run base..head` executes exactly the selected tests.

Safety rules widen selection whenever information is missing (deletions,
renames, import-time code, stale traces, environment changes). A sample of
skipped tests runs anyway as **canaries**.

## Quick start

```bash
pip install -e ".[dev]"
cd your-project
tbs record                      # once, on a clean main checkout (re-run after merges)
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
tbs record --stream       # atomic streaming ingestion (experimental, not TB-scale)
tbs record --pytest-args="-n 4"   # parallel recording (pytest-xdist)

tbs audit main..branch    # full run vs selection: record false skips
tbs stats                 # risk bound, flaky quarantine, trace volatility
tbs replay                # deterministic rule-policy replay over audited history
tbs train                 # train the shadow-mode failure predictor
tbs predict main..branch  # shadow-mode ML ranking (never decides)
tbs prune --keep 10       # prune hot snapshots; immutable history is retained
tbs select --lazy main..branch  # select via SQL indexes (no snapshot JSON)
```

## Validation

- **Unit and integration safety suite** including planted regressions (15
  branches + 40 mutations), retry/migration and streaming rollback tests.
- **Historical Flask 3.1.3 benchmark** (490 tests): 91–95% selection savings,
  zero misses after post-mortem 0001. This is a benchmark, not production proof.
- Synthetic-scale benchmarks exercise local latency/storage trade-offs; they do
  not validate distributed writers, live PostgreSQL, or TB-scale deployment.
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
- PostgreSQL CLI operation, multi-writer generation coordination, and bounded
  total artifact retention are not production-ready. SQLite readers resolve
  published generations through the local pointer.
