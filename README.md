# tbs — Trace-Based Test Selector

Run only the tests affected by a code change. Built following [PLAN.md](PLAN.md)
(Phase 1 MVP complete — see [docs/phase1-retro.md](docs/phase1-retro.md)).

**Kill switch:** if anything seems wrong, just run `pytest`. `tbs` only ever
*selects* tests; when in doubt it falls back to a full run.

## How it works

1. **Record** — `tbs record` runs your suite with per-test coverage and stores
   `{test → files/lines executed}` in `.tbs/traces.db` (SQLite).
2. **Select** — `tbs select base..head` diffs the change, classifies changed
   files (code / test / config / unknown), and intersects with traces.
3. **Run** — `tbs run base..head` executes exactly the selected tests.

Conservative rules guard the blind spots: config changes, deletions, renames,
import-time-only files, stale traces, or environment changes all widen the
selection (up to a full run). ~5% of skipped tests run anyway as **canaries**.

## Quick start

```bash
pip install -e .
cd your-project
tbs record                      # once, on main (re-run after merges)
tbs select main..my-branch      # what would run?
tbs select main..my-branch --explain   # ...and why
tbs run main..my-branch         # run just those
tbs run main                    # uncommitted changes (working tree)
tbs run                         # uncommitted changes vs HEAD
tbs record --pytest-args="-n 4"  # parallel recording (pytest-xdist)
```

## Development

```bash
python -m pytest tests          # 69 tests incl. the planted-regression gate
```

The gate (`tests/integration/test_planted_regressions.py`) replays 10 planted
regression branches in `tests/fixtures/demo_project` and fails if the selector
would miss any known failure. It must always pass.

## Status

- [x] Phase 0 — fixture project + diff classifier
- [x] Phase 1 — file-level MVP ([retro](docs/phase1-retro.md))
- [x] Phase 2 — symbol-level selection + static reference index + config-file
      dependency tracking ([retro](docs/phase2-retro.md)): 55% fewer selected
      tests than Phase 1, comment-only diffs select nothing, still 15/15
      planted regressions caught
- [x] Phase 3 — flakiness & trace-stability handling ([retro](docs/phase3-retro.md)):
      union traces, Jaccard volatility tracking, DeFlaker-style quarantine,
      `tbs audit` + Clopper-Pearson risk bound. Key finding: all 11 initial
      "false skips" were flaky-test label noise, not selector errors
      ([analysis](docs/trace-stability.md))
- [x] Real-project validation on **Flask 3.1.3** (490 tests):
      91–95% selection savings, 0 misses after
      [post-mortem 0001](docs/postmortems/0001-config-dict-key.md) — the audit
      loop caught a true false skip (config-dict-key change) on its first
      real run ([full report](docs/real-project-flask.md),
      [setup script](scripts/setup_flask_testbed.sh))
- [x] Phase 4 (bootstrap) — ML failure prediction in **shadow mode**
      ([report](docs/phase4-bootstrap.md)): mutation-testing data generator,
      10-feature extractor, pure-python logistic regression with walk-forward
      evaluation (100% recall @ 24.7% selection on held-out mutations),
      `tbs train` / `tbs predict`. ML ranks; it never decides.
- [x] Scale hardening ([report](docs/scale-report.md)): 100 modules / 800
      tests / 100 commits benchmark — selection 6–12× faster (deep-base
      4.9s → 0.4s), store 57× smaller (205MB → 3.6MB), `tbs prune` for
      history retention, batched git I/O, per-selection inverted indexes
- [x] Phase 5 — scale-out ([GB-scale playbook](docs/gb-scale-playbook.md)):
      **delta recording** (`tbs record --delta`: 2.8s vs 12s full on the
      800-test repo), **sharded recording** (`--shard K/N`, union-merged),
      **Postgres backend** (`TBS_PG_DSN`, experimental) behind the unchanged
      `TraceStore` interface

## Phase 3 commands

```bash
tbs record --repeat 5     # union traces + stability measurement
tbs audit main..branch    # full run vs selection: record false skips
tbs stats                 # risk bound, flaky quarantine, trace volatility
```
