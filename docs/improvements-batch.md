# Improvements Batch (post-Phase 4)

Five fixes from the "errors & improvements" review, each with regression tests.

## 1. Working-tree (uncommitted) support

`tbs select main` / `tbs run` (default `HEAD`) now diffs the base commit
against the **working tree** — no commit needed. `source_at()` reads the new
code from disk for WORKTREE refs; committed ranges unchanged. Non-ignored
untracked files are added explicitly with `git ls-files --others --exclude-standard`;
ignored untracked files remain invisible.

## 2. Static index caching

The static reference index (one `git show` per Python file) is now built at
most once per commit: in-process memo + persisted in `index_cache` (SQLite).
Selection on the Flask testbed: **~0.25 s** warm.

## 3. Deterministic canaries

`seed=None` now derives the canary seed from the diff itself
(sha256 of base/head/changed paths): same change → same canaries, always.

## 4. pytest-xdist support

Each xdist worker writes its own report part file (`report.json.<pid>`);
the runner merges them. `--pytest-args="-n 4"` passthrough added to
`record`/`audit`. Verified: 47/47 tests captured under `-n 4`
(previously workers overwrote one shared report and lost tests).

## 5. Recording overhead — measured, honestly

| Variant (Flask, 490 tests) | Time |
|---|---|
| Bare suite | 2.0 s |
| Full-session coverage (single collector) | 2.8 s |
| Per-test Coverage objects (original) | 8.4–9.7 s |
| `COVERAGE_CORE=sysmon` | 9.7 s — **no benefit, reverted** |
| **Shared collector, reused across tests (shipped)** | **7.7 s** |

Lesson: the dominant cost is the per-test tracer start/stop lifecycle, not
the tracing itself and not the backend. The shared collector recovers ~20%;
further gains need a purpose-built `sys.monitoring` collector (Phase 5
territory), not more coverage.py tuning. A bug found by our own smoke test
(`_cov = None` left over from the per-test version silently disabled all
recording after the first test) is exactly why every optimization here was
verified against trace content, not just timing.
