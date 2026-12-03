# Post-mortem 0001: Config-dict-key change invisible to traces and name index

**Date:** first real-project audit (Flask 3.1.3 testbed)
**Severity:** true false skip — would have shipped a regression
**Status:** fixed; flask testbed change-02 branch is the permanent regression case

## What happened

Change: `"SESSION_REFRESH_EACH_REQUEST": True → False` inside
`Flask.default_config` (`src/flask/app.py`). The audit found
`tests/test_basic.py::test_session_refresh_vary` failing — and **not
selected**. First true false skip found in the wild.

## Root cause (two stacked blind spots)

1. **Class bodies execute at import time.** `default_config` is a class
   attribute; the changed lines belong to symbol `Flask`, which no test
   trace covers (same collection-time blind spot as module-level constants,
   one level down). The engine noted "changed symbol has no covering test"
   and moved on.
2. **Config keys are strings, not names.** Consumers access the setting via
   `app.config["SESSION_REFRESH_EACH_REQUEST"]` — a string subscript,
   invisible to a Name/Attribute-based static reference index.

## Fix (three parts)

1. `symbols.py`: `changed_names_by_symbol` — for modified class/module
   symbols, diff member assignments **and dict-literal string keys**
   (including dicts wrapped in calls, e.g. `ImmutableDict({...})`). The
   container variable is hashed *without* dict contents so a one-key change
   attributes to the key, not to every referencer of the variable.
2. `imports.py`: index identifier-like string literals as references, and
   make the whole index **symbol-precise**: name → {(file, enclosing
   symbol)}, not name → {file}.
3. `engine.py`: changed symbol with zero coverers → static reference lookup
   on changed member names (symbol-precise) → importer-closure fallback.
   Never silently skip.

## Effect

| Selection for the config-key change | Tests | Missed |
|---|---|---|
| Before fix | 24 | **1 (the regression)** |
| After fix v1 (file-level refs) | 432 | 0 |
| After fix v2 (key-level attribution) | 321 | 0 |
| After fix v3 (symbol-precise refs) | **43** | **0** |

## Lessons

- The blind-spot taxonomy (PLAN §2.4) was correct but incomplete: "collection-
  time code" is not just module level — **class bodies and dict-valued
  configuration are the same problem wearing a different hat**.
- `--explain` + per-test reasons made the root cause findable in minutes.
- The audit loop caught, on its FIRST real-project run, exactly the class of
  bug it exists to catch. Keep it forever.
- Precision matters as much as recall: the naive fix (file-level reference)
  was "safe" but selected 88% of the suite — a selector that selects
  everything is just CI with extra steps.
