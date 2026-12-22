# Scale Report: More Commits, More Code

Benchmark: `scripts/benchmark_scale.py` — synthetic repo, **100 modules /
800 tests / 100 commits**, 4 trace snapshots spread across history, real
semantic changes per commit (function bodies, not comments).

## What broke at scale (and got fixed)

| # | Problem found by the benchmark | Fix |
|---|---|---|
| 1 | Snapshot walk parsed the full JSON record for **every ancestor** | Fetch snapshot hash set once, parse exactly one record |
| 2 | Selection scanned all N tests **per changed file/symbol** | Inverted indexes (file/symbol/dep/testfile → tests) built once per selection |
| 3 | One `git show` subprocess **per file** (index build + semantic diffs) | Batched `git cat-file --batch`: whole index in 1 call; changed sources prefetched in 2 calls |
| 4 | Store bloat: full JSON record duplicated into SQL, per-(test,file) rows | zlib-compressed records; new `trace_files` table = one row per (commit, file) with compressed test-id sets |
| 5 | Hot snapshot history growth | `tbs prune --keep N` deletes hot snapshots/indexes/manifests (outcomes and immutable generation history preserved) |

## Numbers: before → after

| Metric | Before | After |
|---|---|---|
| Single-module change | 157 ms | ~190 ms (unchanged; already fast) |
| 20-module change | 1,371 ms | **228 ms (6×)** |
| Selection, base 50 commits deep | 2,368 ms | **331 ms (7×)** |
| Selection, base 95 commits deep | 4,903 ms | **404 ms (12×)** |
| **Store size (4 snapshots)** | 204.8 MB | **3.6 MB (57×)** |
| Store per snapshot (800 tests) | ~29 MB | **~0.9 MB** |

Recording: ~11–14 s per 800-test snapshot (dominated by per-test tracer
start/stop; see docs/improvements-batch.md #5).

## Selection quality at scale (not just speed)

- Single-module change: 44/800 selected (5.5%)
- 20-module change: 116/800 (14.5%)
- 95-commit-deep diff (every module changed): 401/800 (50% — genuinely wide)

## Historical scope and retention boundary

These are historical local-benchmark numbers. Selection now also requires the
snapshot tree to match the diff base tree; stale-tree cases fail open and must
be rerun before citing the latency/selection figures as current performance.

At ~0.9 MB per hot snapshot, a 10,000-test suite was extrapolated to ≈11 MB per
snapshot. `tbs prune --keep 10` bounds only hot snapshot visibility, **not total
repository size**: immutable manifests, deltas, and content blobs remain until a
complete generation-retention policy is implemented. Recording time remains the
practical ceiling (~15 ms/test in this benchmark), motivating delta/sharded
recording.
