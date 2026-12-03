# Phase 1 Retrospective

**Status: COMPLETE.** All exit criteria from PLAN.md §6/§1.7 met.

## Exit criteria scorecard

| Criterion | Result |
|---|---|
| All 10 planted regressions caught | ✅ 10/10, zero false skips |
| `tbs diff / record / select / run` working | ✅ end-to-end on fixture |
| Audit-ready outcome recording | ✅ outcomes stored per snapshot |
| Determinism | ✅ same inputs → identical selection (tested) |
| Own test suite | ✅ 69 tests (unit + integration gate) |

## Measured numbers (fixture project, 45 tests)

| Branch | Change type | Selected | Saved | Missed |
|---|---|---|---|---|
| reg-01/02/04/05 | constants.py (import-time) | 45/45 | 0% | 0 |
| reg-03 | narrow auth.py change | 13/45 | **72%** | 0 |
| reg-06 | settings.yaml | 45/45 | 0% | 0 |
| reg-07 | .env.example (no dependent test) | 45/45 | 0% | 0 |
| reg-08 | function deletion | 30/45 | 34% | 0 |
| reg-09 | breaking rename | 26/45 | 43% | 0 |
| reg-10 | wide db.py change | 45/45 | 0% | 0 |

- Recording overhead: **~1.2× suite time** (1.1s vs 0.9s baseline; 45 tests)
- False-selection rate on narrow changes: ~60–70% (file-level granularity cost, as predicted)

## Findings

1. **Import-time coverage is the dominant blind spot.** `constants.py` is executed
   once at import, before any test context exists → no trace covers it → R5
   select-all fires. 4 of 10 regressions hit this. **This is the #1 target for
   Phase 2** (static import graph: changed constant → importing modules → their
   covering tests would cut reg-01 from 45 to ~30 selected).
2. **coverage.py dynamic contexts are unusable for per-test attribution** —
   `dynamic_context=test_function` auto-switches context on any `test_*`
   function call, overriding manual `switch_context()`. Solved with a fresh
   `Coverage` collector per test (start in setup, harvest in teardown).
   Cost: negligible at this scale.
3. **pytest rootdir leakage**: a parent `pyproject.toml` silently changes nodeid
   paths. Fixed by forcing `--rootdir=<repo>` in the recorder.
4. **`.pyc` staleness hazard**: same-size edits committed within the same second
   can be served from stale bytecode. Recorders/CI should clear `__pycache__`
   or use `PYTHONDONTWRITEBYTECODE=1` when hopping between commits.
5. Test-coupled-to-constant anti-pattern found in our own fixture (tests imported
   the constant they asserted on, making regressions invisible) — fixed by
   asserting literals. Worth a lint rule for real projects.

## Deviations from PLAN.md

- Fixture app is dependency-free pure Python instead of Flask (coupling
  structure preserved; removes install fragility).
- Coverage contexts approach replaced by per-test collectors (finding #2).
- 10 regression branches implemented as git branches off `main` (not sequential
  commits) so each is independently diffable: `tbs select main..reg-XX`.

## Phase 2 priorities (ranked by measured waste)

1. Static import graph for collection-time files (kills the 0%-savings cases)
2. Symbol-level (AST-hash) selection
3. Config-file dependency tracking (R2 currently selects all)
