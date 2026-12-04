# Phase 5 & the GB-Scale Playbook

How `tbs` scales from a 45-test fixture to a gigabyte-size monorepo, with the
measured numbers behind each design choice.

## The three Phase 5 mechanisms (implemented)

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

### 3. Postgres backend — `TBS_PG_DSN`

`PostgresTraceStore` implements the identical `TraceStore` interface
(snapshots, file index, outcomes, stability, audits, cache, pruning).
Activate with:

```bash
pip install -e ".[postgres]"
export TBS_PG_DSN=postgresql://user:pass@host:5432/tbs
tbs record --delta
```

Everything above the store is untouched. **Experimental**: the live round-trip
test runs only when a DSN is present (CI without a server skips it).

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
| 100k tests, GB repo | select seconds; snapshot ~110 MB (prune --keep 10 ≈ 1 GB); full record only nightly, sharded across workers; delta per merge in seconds |

## Operating rules at scale

1. **Per merge:** `tbs record --delta` (seconds) + `tbs select` for PRs.
2. **Nightly:** full sharded record (fresh traces, new/deleted tests, drift
   reconcile) + `tbs prune --keep 10` to bound storage.
3. **Retention:** snapshots are the large objects; outcomes are small and
   kept forever for the ML history.
4. **When SQLite is enough, use it.** Postgres is for multi-writer CI fleets,
   not for laptops. Measured trigger: concurrent recorders or >1 GB of
   retained snapshots.

## What is NOT done yet (honest list)

- The Postgres backend is untested against a live server in this environment
  (no Postgres available); the interface and round-trip test are in place.
- A purpose-built `sys.monitoring` collector could cut recording overhead
  further; per-test start/stop is still the recording cost floor.
- Cross-repo monorepo sharding *by package* (rather than by test count) is a
  policy choice, not yet automated.
