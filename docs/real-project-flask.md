# Real-Project Testbed: Flask 3.1.3

Setup: `scripts/setup_flask_testbed.sh` (testbed is gitignored; recreated on demand).

## First-contact numbers

| Metric | Fixture (demo_project) | Flask 3.1.3 |
|---|---|---|
| Tests | 47 | 490 (484 pass, 5 skip, 1 pre-existing fail) |
| Suite time (bare) | ~0.9 s | ~1.2 s |
| `tbs record` time | ~0.9 s (≈1×) | ~8.4 s (≈7×) |
| Tests with symbol traces | 47/47 | 485/490 |

## Selection quality on realistic changes

| Change | New failures | Selected | Saved | Missed |
|---|---|---|---|---|
| change-01: runtime break in `helpers.get_flashed_messages` | 2 | 27/490 | 94% | 0 |
| change-02: config-dict-key default flip | 1 | 43/490 | 91% | 0 (after post-mortem 0001 fix; was 1 miss before) |
| change-03: comment-only | 0 | 24/490 (mostly canaries) | 95% | 0 |

## Real-world friction found (and handled)

1. **pytest version coupling**: flask's suite uses `_pytest.monkeypatch.notset`,
   removed in pytest 9 → dedicated `.venv-flask` with `pytest<9`;
   `tbs record --python <interpreter>` added. `tbs` itself must be installed
   in the target venv (plugin import).
2. **Pre-existing failures** (1 in flask, 6 after env differences): the audit
   now subtracts baseline failures (`failing_tests_at`) — a test failing
   identically at the base commit is not a regression.
3. **Recording overhead 7×** on a real codebase (per-test collector
   start/stop dominates; `source=` restriction didn't help much). Acceptable
   at this size; for large suites the Phase 5 options are `sys.monitoring`
   backend or sharded rotation recording.
4. **True false skip on first audit** → [post-mortem 0001](postmortems/0001-config-dict-key.md):
   config-dict-key changes were invisible (import-time class body + string-key
   access). Fixed with key-level change attribution + symbol-precise static
   reference index; selection for that change went 432 → 43 with 0 misses.

## Verdict

The fixture taught us correctness; Flask taught us the failure modes that
actually occur. The audit loop paid for itself on day one.
