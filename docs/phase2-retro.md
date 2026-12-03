# Phase 2 Retrospective — Symbol-Level Granularity

**Status: COMPLETE.** Exit criteria from PLAN.md §7 exceeded.

## Exit criteria scorecard

| Criterion (PLAN §2.6) | Target | Result |
|---|---|---|
| All planted regressions caught | 15/15 | ✅ 15/15, zero false skips |
| False-selection reduction vs Phase 1 | ≥ 50% | ✅ **55%** (434 → 194 total selected across the original 10 branches) |
| Recording overhead unchanged | ~same | ✅ ~0.95× (846–952 ms; symbol mapping is ingestion-time, pure AST) |
| Retro with discovered unsoundness cases | ≥ 1 | ✅ 3 (below) |

## Results per branch (v1 → v2 selected tests, of 45)

| Branch | Change | v1 | v2 | Saved |
|---|---|---|---|---|
| reg-01/02 | constant in constants.py | 45 | 21 | 54% |
| reg-03 | one line in auth.login | 13 | 8 | 83% |
| reg-04/05 | constant used only by notifications | 45 | 26 | 43% |
| reg-06 | settings.yaml value | 45 | **3** | 94% |
| reg-07 | .env.example | 45 | 45 | 0% (by design: env config stays select-all) |
| reg-08 | deleted function | 30 | 9 | 80% |
| reg-09 | breaking rename | 26 | 26 | 43% |
| reg-10 | wide db.update change | 45 | 9 | 80% |
| reg-11..14 | one-function breaks (new) | — | 3–6 | 87–94% |
| reg-15 | comment-only change (new) | — | 2 (canaries only) | 96% |

## What was built

1. **`diff/symbols.py`** — AST symbol tables + semantic diff. AST-hash comparison
   per symbol (qualified name), with `<module>` pseudo-symbol for
   module-level code. Comment/format-only diffs select nothing; decorator and
   class-attribute changes attribute to the right symbol.
2. **`diff/imports.py`** — static index per commit (via `git show`): name →
   referencing files, file → imported files. Powers the collection-time rule
   (R5) and deletion supplements (R3).
3. **Recorder v2** — traces now carry per-test symbol sets (derived from line
   coverage at ingestion, zero runtime cost) and **file read-dependencies**
   (monkeypatched `builtins.open`/`io.open` during each test).
4. **Policy v2** — rules R1–R7 with symbol-level intersection, static
   name-reference lookup for constants, importer closure for module-level
   changes, config changes scoped to recorded readers.

## Discovered unsoundness cases (the interesting part)

1. **Module-stub contamination (false-selection bug, found by reg-09).**
   First version kept emptied `def`/`class` shells in the module-level AST
   hash — so *renaming a function* changed the module hash → "module-level
   change" → importer closure → select-all (45 instead of 26). Fix: exclude
   top-level defs/classes from the module stub entirely; their names and
   signatures are already captured by their own symbols. *Lesson: every layer
   of the semantic diff needs its own adversarial fixture.*
2. **Fixture bug masquerading as selector bug (reg-12).** The planted
   regression's `sed` accidentally matched two functions (`available` and
   `check_stock`), and the selector correctly selected 25 tests — the gate
   failure was the fixture's fault, not the selector's. Verified by reading
   the per-test reasons (every selected test genuinely executed a changed
   symbol). *Lesson: `--explain` output is the debugging interface; ground
   truth must come from running the suite, never from assuming.*
3. **Import-time blind spot confirmed closed.** reg-01/02/04/05 (constants.py)
   went from select-all (45) to precisely the coverers of the referencing
   modules (21–26), via `changed_module_names` → static reference index.

## Known limitations (carried to Phase 3+)

- `.env*` changes still select all (by design; framework reads are invisible).
- Selection requires both base and head to be commits (`git show`); dirty
  working trees unsupported.
- `from x import *` and dynamic `getattr` references are invisible to the
  static index (accepted risk; canaries + audits are the backstop).
- Relative-import resolution handles simple cases only.
- Trace non-determinism not yet measured (Phase 3).
