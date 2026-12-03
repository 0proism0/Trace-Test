# Trace Stability & Flakiness Report (Phase 3, Step 3.1)

Experiment: recorded the same commit (`8858eab8`, fixture demo_project)
**10 times** and measured, per test, the Jaccard similarity of executed
symbol sets across runs: `|∩ runs| / |∪ runs|`.

## Results

| Metric | Value |
|---|---|
| Tests measured | 47 |
| Runs per test | 10 |
| Fully stable traces (Jaccard = 1.0) | **47/47 (100%)** |
| Volatile traces (Jaccard < 0.9) | 0 |
| Flaky outcomes (pass AND fail at same commit) | **2/47 (4.3%)** |

## The key finding: outcome flakiness ≠ trace volatility

The two planted flaky tests (`test_flaky_random`, `test_flaky_timing`) flip
pass/fail frequently (13p/5f and 16p/8f across runs) — **yet their traces are
perfectly stable (Jaccard = 1.0)**. They execute the same code every run;
only the *outcome* is random.

This has a direct design consequence, validated the hard way: the first
15-audit run reported **11 "false skips" — every single one a flaky test
failing at random**, which no selector could ever "catch". After applying the
DeFlaker rule (a failure of a quarantined-flaky test that was not
trace-relevant to the change is label noise, not a missed regression), the
same audits report **0 false skips in 15 audits**.

Defense implications, now implemented:

1. **Union traces** (`tbs record --repeat N`): stored trace = union across
   runs. Can only over-select — safe by construction.
2. **Volatility tracking**: per-test Jaccard in `test_stability`; tests with
   Jaccard < 0.9 are flagged (none in this fixture — real projects with
   dict-ordering/timing-dependent *paths* will have some; the fixture's
   flakiness is outcome-only).
3. **Flaky quarantine**: `tbs stats --flaky` lists tests with pass+fail at the
   same commit; the auditor excludes their random failures from the
   false-skip count and the risk bound.

## Risk bound (Step 3.3)

```
risk: 0 false skip(s) in 15 audit(s) -> 95% CI upper bound: 18.1%
```

Honest interpretation: 15 clean audits prove very little (bound ≈ 18%).
Per the Clopper-Pearson math, reaching the G2 target of ≤ 0.1% requires
~3,000 clean audits — i.e., the audit loop must run continuously in CI over
months. The bound is printed on every `tbs audit` and only ever moves with
evidence.
