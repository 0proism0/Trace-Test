# Phase 3 Retrospective — Noise, Flakiness, Risk

**Status: COMPLETE (lean mode).** Exit criteria from PLAN.md §3.6 met.

## Exit criteria scorecard

| Criterion | Target | Result |
|---|---|---|
| Trace-stability report with real numbers | yes | ✅ [docs/trace-stability.md](trace-stability.md): 10 runs, 47 tests, 100% Jaccard = 1.0 |
| ≥ 2 flaky tests found & quarantined | planted 2, detect both | ✅ both detected within 10 runs; `tbs stats --flaky` |
| `tbs stats --risk` defensible bound | ≥ 200 audits ideal | ⚠️ 15 clean audits → bound 18.1% (honest; needs continuous CI audits to tighten — by design) |
| All planted regressions still caught | 15/15 | ✅ + audits confirm 0 true misses |

## What was built

1. **Union traces** — `tbs record --repeat N`; repeated recordings of one
   commit merge by set union (over-select only ⇒ safe). Stability computed
   from the *raw* per-run record before merging.
2. **Volatility tracking** — per-test Jaccard across runs in
   `test_stability`; `tbs stats --volatility` flags Jaccard < 0.9.
3. **DeFlaker-style flaky detection** — pass AND fail at the same commit ⇒
   flaky; `tbs stats --flaky` lists the quarantine set.
4. **`tbs audit base..head`** — runs the full suite, compares with the
   selection, records true misses vs flaky-fails separately in `audit_log`.
5. **Clopper-Pearson risk bound** — pure-python bisection; printed by every
   audit and by `tbs stats --risk`.

## The headline finding (worth a blog post)

First 15-audit run: **11 "false skips" — 100% of them were flaky tests
failing at random**, not selector errors. After the DeFlaker rule (quarantined
flaky test + not trace-relevant ⇒ label noise, excluded), the same audits
report **0 true misses**. Also measured: the flaky tests' *traces* are
perfectly stable (Jaccard 1.0) — **outcome flakiness and trace volatility are
independent failure modes** and need separate instruments. Full write-up in
[trace-stability.md](trace-stability.md).

## Bugs found by our own tests this phase

- Stability was computed on the union-merged record instead of the raw run
  (inflated Jaccard) — caught by `test_stability_jaccard`.
- `_union_records` mutates its input in place — reordering fixed it.

## Deviations from PLAN.md (lean mode, agreed with user)

- Stability experiment: 10 runs on the fixture instead of 10× on two projects
  (real-project testbed deferred until the tool is pointed at one).
- Audit volume: 15 audits instead of ≥ 200; the bound is reported honestly and
  the audit loop is the intended long-running instrument.
- Flaky quarantine affects audit accounting now; CI-retry behavior and
  ML-deselection exclusions activate in their respective phases.
