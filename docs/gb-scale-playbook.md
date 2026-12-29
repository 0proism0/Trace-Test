# Phase 5 & the GB-Scale Playbook

How `tbs` scales from a 45-test fixture to a gigabyte-size monorepo, with the
measured numbers behind each design choice.

## Recording mechanisms and a future scale architecture

### 1. Delta recording — `tbs record --delta`

Re-records ONLY the tests affected since the last snapshot (computed by the
same selection engine), then merges fresh traces into the new snapshot.

Measured on the 800-test scale repo: **129 re-recorded in 2.8 s** (multi-commit
gap) vs **~12 s full record**. For a typical single-commit merge (~8 tests) it
is sub-second. Cost becomes proportional to *change size*, not *suite size*.

**Mandatory companion: a nightly full record.** Delta snapshots inherit old
tests, so only a full record discovers new tests, drops deleted ones, and
corrects drift. Incremental systems eventually disagree with reality; the
nightly run is the reconcile.

### 2. Sharded recording — `tbs record --shard K/N`

Splits the suite into N deterministic shards (by nodeid order); each shard
union-merges into the same snapshot. Run the shards on different CI workers
to parallelize recording, or rotate one shard per merge (every test gets a
fresh trace every N merges).

### 3. Postgres backend — experimental direct store only

`PostgresTraceStore` implements a legacy subset of the store API. It is **not
CLI-compatible**: setting `TBS_PG_DSN` for CLI commands currently fails fast
rather than silently dropping audit ownership or missing newer methods. The
opt-in direct-store round trip still requires a live DSN; SQLite is the only
supported CLI backend. The diagram below is a future architecture, not a
currently supported deployment.

## The GB-scale architecture

```
                ┌──────────────── CI fleet (N workers) ────────────────┐
                │  worker i: tbs record --shard i/N  (or --delta)       │
                └───────────────────────┬──────────────────────────────┘
                                        ▼
                            Postgres trace store (shared)
                                        ▲
        PR jobs: tbs select base..head (read-only, ms) ┘
```

| Scale | Expected behavior (extrapolated from benchmarks) |
|---|---|
| 800 tests (measured) | select 0.2–0.4 s; snapshot ~0.9 MB; full record ~12 s |
| 10k tests | select ~1 s; snapshot ~11 MB; full record ~2 min → use delta/shards |
| 100k tests, GB repo | Hypothetical only: requires sharding, real storage validation, and complete artifact retention; not certified |

## Operating rules at scale

1. **Per merge:** `tbs record --delta` (seconds) + `tbs select` for PRs.
2. **Nightly:** full sharded record (fresh traces, new/deleted tests, drift
   reconcile) + `tbs prune --keep 10` to bound hot snapshot visibility.
3. **Retention:** outcomes are retained for ML history; immutable manifests,
   deltas, and blobs are also retained. Total storage is not bounded until
   generation/blob retention is implemented.
4. **When SQLite is enough, use it.** PostgreSQL multi-writer CI fleets are a
   future architecture, not a supported current configuration.

## Measured at 1,000 modules / 8,000 tests / 200 commits (benchmark)

- Recording: ~400 s per full 8,000-test snapshot (use --delta / --shard)
- Selection: 0.2–0.25 s when a snapshot is within the 50-commit walk;
  deep-base with hundreds of changed files: ~9 s (wide diff dominates).
  Note: with only 3 snapshots per 200 commits, several benchmark cases
  correctly fell back to FULL RUN (walk > 50). Current builds additionally
  require an identical snapshot/base tree, so these historical timings must
  be rerun before being cited as current results.
- Store: ~100 MB for 3 full snapshots (zlib + compact per-file index)
- Language note: profiling showed the pure-Python training loops, not Python
  itself, were the cost — NumPy/SciPy vectorization + batched git I/O +
  incremental dataset building removed most of it without any rewrite.
  See statistics-review-response-round4.md.

## What is NOT done yet (honest list)

- The Postgres backend is untested against a live server in this environment
  and is gated off for CLI use; only a direct-store prototype exists.
- SQLite readers use the generation pointer, but multi-writer coordination is
  not wired to a server and retention does not yet bound immutable history.
- A purpose-built `sys.monitoring` collector could cut recording overhead
  further; per-test start/stop is still the recording cost floor.
- Cross-repo monorepo sharding *by package* (rather than by test count) is a
  policy choice, not yet automated.
