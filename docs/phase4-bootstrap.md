# Phase 4 (Bootstrap): ML Failure Prediction — Shadow Mode

**Status: infrastructure complete, model in SHADOW mode (ranks, never decides).**
Per PLAN §4.7, promotion to active deselection requires weeks of clean shadow
data on a real deployment; the deterministic selector remains the floor.

## The data problem, and the mutation-testing solution

PLAN §4 requires months of outcome history. Bootstrap: `scripts/gen_mutation_data.py`
applies random single-site mutations (comparison flips, boolean flips,
`and`→`or`, numeric bumps) inside random function bodies of the fixture,
commits each on its own branch, runs the full suite, and records real
`(change, test, failed?)` labels. 40 mutations ⇒ 2,553 labeled pairs,
91 positives (3.6% — realistically imbalanced).

Bonus finding: the deterministic selector missed **0 of 40 mutations** —
an independent safety validation beyond the hand-planted regressions.

## What was built

| Component | File | Notes |
|---|---|---|
| Feature extraction | `predict/features.py` | 10 features per (change, test): symbol/file overlap, module-level flag, config flag, delete/rename, change size, historical fail rate, flakiness, same-file-test |
| Model | `predict/model.py` | Pure-python logistic regression, L2, class-imbalance `pos_weight`, JSON persistence, coefficient `explain()` |
| Training + eval | `predict/train.py` | Walk-forward (time-ordered) evaluation — never random splits; operating curve as the deliverable; refuses to train on < 200 pairs / < 15 positives |
| CLI | `tbs train`, `tbs predict` | `predict` is explicitly labeled SHADOW |

## Results — CORRECTED after the statistics review (#4 leakage, #5 calibration)

**The numbers below are superseded.** The original 100%-recall result was
largely an artifact of temporal feature leakage (history features included
the run being predicted). After as_of cutoffs and Platt calibration:

| τ | Selection rate | Recall (leak-free) |
|---|---|---|
| 0.2 | 20.7% | 76.9% |
| 0.1 | 24.8% | 94.2% |
| 0.01 | 74.5% | 100% |

Calibration: Brier 0.075 → 0.024. Full details:
[statistics-review-response.md](statistics-review-response.md).

## Original results (fixture, mutation dataset) — WITH LEAKAGE, do not cite

Walk-forward on 2,039 held-out pairs (49 held-out positives):

| τ | Selection rate | Recall |
|---|---|---|
| 0.5 | 24.6% | 98.0% |
| 0.2 | 24.7% | **100%** |
| 0.01 | 34.4% | 100% |

Top learned coefficients (sanity: they match intuition):

```
symbol_overlap        +2.26     (executes a changed symbol → most likely to fail)
module_level_changed  +1.55
is_flaky              −1.24     (flaky failures were dropped from labels)
hist_fail_rate        +0.97
config_or_data        +0.85
```

## Honest limitations

1. **Fixture-scale data.** 2.5k pairs from one small codebase proves the
   plumbing, not the model. Real promotion criteria (PLAN §4.7) require
   shadow operation on real commits for ≥ 4 weeks with zero would-be misses.
2. **Ranking is coarse**: on `reg-01`, a non-failing notification test
   outranked some real failures. Expected at this scale; more mutation data +
   real history will sharpen it.
3. **ML deselection is NOT enabled anywhere.** `tbs select`/`run`/`audit`
   are 100% deterministic. The model only answers "how risky is each test?"
4. Label-noise handling follows PLAN §4.4: quarantined-flaky failures are
   dropped from training; pre-existing baseline failures are not labels.

## Promotion path (unchanged from plan)

1. Run `tbs train` periodically as audit history accumulates (mutation
   generator + nightly CI audits).
2. Shadow divergence report: cases where model would deselect a
   deterministically-selected test that then failed ⇒ automatic no-promotion.
3. Promotion = config flag, conservative mode only (model may shrink
   trace-overlap selection, never bypass hard floor rules), kill switch
   `TBS_DISABLE_ML=1`.
