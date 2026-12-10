# Changelog

## 0.2.0 — Architecture-complete release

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

**Scale**: delta + sharded recording with manifest-gated publication,
streaming chunked recorder (bounded memory), content-addressed trace blobs,
storage deltas with checkpoints, blob-hash incremental git indexing,
lazy SQL selection (zero snapshot-JSON loads), integer interning,
generation-based publication protocol, S3-semantics object store,
Parquet/NDJSON export, retention policies, certification harness.

**Validation**: 149 tests; 15 planted regressions + 40 mutations + Flask
(490 tests) all caught; 12 rounds of external statistical review responded
to with code and regression tests.

## 0.1.0 — Initial MVP

File-level coverage-based selection, SQLite trace store, CLI
record/select/run.
