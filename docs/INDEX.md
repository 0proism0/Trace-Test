# Documentation Index

## Plan & architecture
- [PLAN.md](../PLAN.md) — the original 6-phase research plan
- [architecture-phase1.md](architecture-phase1.md) — recorder/identity/manifest/content
- [architecture-phase2.md](architecture-phase2.md) — streaming/interning/deltas/incremental git
- [architecture-phase3.md](architecture-phase3.md) — generations/object store/coordination
- [architecture-phase4-5.md](architecture-phase4-5.md) — analytics/retention/certification
- [gb-scale-playbook.md](gb-scale-playbook.md) — scale operations + measured numbers
- [ci-integration.md](ci-integration.md) — GitHub Actions recipes

## Measurement reports
- [phase1-retro.md](phase1-retro.md) — file-level MVP results
- [phase2-retro.md](phase2-retro.md) — symbol-level results
- [trace-stability.md](trace-stability.md) — Jaccard experiment + the flakiness finding
- [real-project-flask.md](real-project-flask.md) — Flask 3.1.3 validation
- [scale-report.md](scale-report.md) — 100 modules/800 tests/100 commits
- [improvements-batch.md](improvements-batch.md) — worktree/xdist/determinism/recording
- [phase4-bootstrap.md](phase4-bootstrap.md) — ML shadow mode
- [tb-stage-progress.md](tb-stage-progress.md) — TB components

## Statistics review responses (12 rounds)
- [round 1](statistics-review-response.md) — audit counting, Jaccard, canaries, leakage, weighted probabilities, flaky tests
- [round 2](statistics-review-response-round2.md) — real leakage fix, Fisher ordering, grouped calibration, pos_weight, delta evidence, bounds
- [round 3](statistics-review-response-round3.md) — prediction_time pipeline, Fisher double-count, self-labeling, Platt raw/cal order, symbolic base
- [round 4](statistics-review-response-round4.md) — numerics + performance (NumPy/L-BFGS, incremental dataset)
- [round 5](statistics-review-response-round5.md) — production audit lifecycle, pending exclusion, lazy wiring, numeric fallbacks
- [round 6](statistics-review-response-round6.md) — audit_id label ownership + shard publication gate
- [round 7](statistics-review-response-round7.md) — edge cases (zero-owned, pending, mixed plans, duplicates)
- [round 8](statistics-review-response-round8.md) — exactly one outcome per real execution
- [round 9](statistics-review-response-round9.md) — published universe == validated manifest
- [round 10](statistics-review-response-round10.md) — universe invariant for full recording
- [round 12](statistics-review-response-round12.md) — chunk boundaries + full retry idempotency

## Post-mortems
- [0001-config-dict-key.md](postmortems/0001-config-dict-key.md) — config-dict-key false skip

## Combined roadmap
- [combined-plan-sprint.md](combined-plan-sprint.md) — audit identity, lazy selection, canary history, Holm
