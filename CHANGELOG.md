# Changelog

## Unreleased — safety hardening

- Fail open for new/untracked tests, collection/config/conftest changes,
  unknown dependencies, corrupt snapshots, and stale-base snapshots.
- Require clean, complete, interpreter-identified recordings; add the
  `TBS_DISABLE=1` full-run kill switch and a safe `tbs run` CI recipe.
- Make SQLite streaming publication atomic, immutable on retry, and consistent
  with fresh-universe/stability semantics; add rollback and migration tests.
- Gate PostgreSQL CLI use, make exports content-keyed and corruption-safe, and
  account for historical references during retention candidate discovery.
- Keep ML shadow-only while fixing historical reconstruction, flaky labels,
  walk-forward calibration, undefined recall, and saved-model provenance.

## 0.2.0 — Local architecture prototypes

**Core**: symbol-level trace-based test selection for Python/pytest.
Per-test coverage recording, AST semantic diffs, static reference indexes,
config-file dependency tracking. Works on committed ranges and uncommitted
working trees.

**Safety machinery**: audit loop with false-skip measurement, canary
sampling with history and exploration preference, DeFlaker-style flaky
quarantine, Clopper–Pearson audit risk bounds with correct event counting,
Fisher exact regression tests with Holm correction, recall lower bounds.

**ML (shadow only)**: 10-feature logistic failure predictor with NumPy/L-BFGS
training, walk-forward audit-grouped evaluation, Platt calibration with
independent eval splits, mutation-testing data generator, `tbs replay`.

**Scale prototypes**: delta + sharded recording with manifest-gated publication,
streaming chunked recorder, content-addressed trace blobs,
storage deltas with checkpoints, blob-hash incremental git indexing,
lazy SQL selection (zero snapshot-JSON loads), integer interning,
standalone generation-publication protocol, S3-semantics object store,
Parquet/NDJSON export, retention policies, certification harness.

**Historical validation**: 15 planted regressions + 40 mutations + Flask
(490 tests) all caught; external statistical reviews responded to with code and
regression tests. Test counts and benchmark numbers are snapshots in time, not
production or distributed-scale certification.

## 0.1.0 — Initial MVP

File-level coverage-based selection, SQLite trace store, CLI
record/select/run.
