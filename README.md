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
pip install -e ".[dev]"         # includes pytest-xdist, ruff, mypy
python -m pytest tests          # full suite incl. the planted-regression gate
ruff check src tests            # lint
ruff format --check src tests   # formatting
mypy src --ignore-missing-imports
python -m build                 # wheel includes schema.sql (package-data)
```

The gate (`tests/integration/test_planted_regressions.py`) replays 10 planted
regression branches in `tests/fixtures/demo_project` and fails if the selector
would miss any known failure. It must always pass.

## What it does today

- **Symbol-level selection** — comment-only diffs select nothing; a
  one-function change selects only the tests that execute it. Config-file
  changes select only the tests recorded reading them.
- **Works on uncommitted changes** (`tbs run`), committed ranges, and
  parallel suites (`--pytest-args="-n 4"`).
- **Safety instrumentation** — audits, canaries, flaky-test quarantine, and a
  statistical false-skip bound (`tbs stats --risk`). Validated on 15 planted
  regressions, 40 mutations, and Flask 3.1.3 (490 tests, 91–95% savings,
  zero misses).
- **ML failure prediction in shadow mode** — `tbs train` / `tbs predict`;
  the model ranks tests but never decides what to skip.
- **Scales with your history** — deep-history selection in ~0.4s, ~1MB per
  800-test snapshot, `tbs prune` retention. See
  [scale report](docs/scale-report.md).
- **Scale-out recording** — `tbs record --delta` (incremental, seconds per
  merge) and `--shard K/N` (parallel workers); optional Postgres backend via
  `TBS_PG_DSN`. See the [GB-scale playbook](docs/gb-scale-playbook.md).

Engineering notes and measurement reports live in [docs/](docs/).

## More commands

```bash
tbs record --repeat 5     # union traces + stability measurement
tbs audit main..branch    # full run vs selection: record false skips
tbs stats                 # risk bound, flaky quarantine, trace volatility
```
