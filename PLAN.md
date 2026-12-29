# Building a Research-Grade Trace-Based Test Selector
## A Complete Step-by-Step Plan

**Project codename:** `tbs` (Trace-Based Selector)
**Document version:** 1.0
**Estimated total effort:** 6–12 months for one engineer (or 3–6 months for a small team), following the phased approach below. Each phase produces a working, useful system — you are never more than one phase away from something shippable.

---

# Table of Contents

1. [Vision and Philosophy](#1-vision-and-philosophy)
2. [Background: How Test Selection Works](#2-background-how-test-selection-works)
3. [Goals, Non-Goals, and Success Metrics](#3-goals-non-goals-and-success-metrics)
4. [System Architecture Overview](#4-system-architecture-overview)
5. [Phase 0: Foundations and Environment Setup](#5-phase-0-foundations-and-environment-setup)
6. [Phase 1: The MVP — File-Level Coverage-Based Selector](#6-phase-1-the-mvp--file-level-coverage-based-selector)
7. [Phase 2: Method-Level Granularity](#7-phase-2-method-level-granularity)
8. [Phase 3: Handling Noise and Flakiness](#8-phase-3-handling-noise-and-flakiness)
9. [Phase 4: ML-Based Predictive Selection](#9-phase-4-ml-based-predictive-selection)
10. [Phase 5: Distributed Trace Storage and Scale](#10-phase-5-distributed-trace-storage-and-scale)
11. [Evaluation Methodology](#11-evaluation-methodology)
12. [Safety Mechanisms and Failure Modes](#12-safety-mechanisms-and-failure-modes)
13. [Timeline and Milestones](#13-timeline-and-milestones)
14. [Risks and Mitigations](#14-risks-and-mitigations)
15. [Reading List](#15-reading-list)
16. [Appendices](#16-appendices)

---

# 1. Vision and Philosophy

## 1.1 The problem we are solving

Modern software projects accumulate tests faster than they accumulate code. A project with 50,000 tests that takes 3 hours to run in CI is not unusual — it is the norm at scale. Every pull request triggers this suite, developers wait, machines burn, and eventually teams respond in one of three bad ways:

1. **They run everything anyway** and accept slow feedback (velocity dies).
2. **They stop running tests** before merging and rely on post-merge detection (quality dies).
3. **They manually curate "relevant" test lists** (correctness dies — humans are terrible at this).

A trace-based test selector solves this by answering one question with data instead of guesswork:

> **Given a code change, which tests could possibly be affected by it?**

The answer comes from *execution traces*: recordings of which code each test actually ran during previous test executions. If test T has never executed any line that changed in this commit, then running T cannot tell you anything new about this commit — so skip it.

## 1.2 Why "research-grade" is the goal

A naive version of this tool is a weekend project (and Phase 1 of this plan is exactly that). But the naive version has fatal flaws in production:

- It is **file-level**, so it over-selects massively (a one-line change in a 5,000-line file selects every test that touches that file).
- It **trusts traces blindly**, but traces are non-deterministic — the same test on the same commit can produce different traces.
- It is **binary** (select or skip), but real engineering needs a **risk dial**: "I'm willing to miss 0.1% of regressions to save 95% of compute."
- It **does not scale**: per-test traces across millions of commits is a data infrastructure problem.
- It creates a **feedback loop**: tests it always skips generate no new data, so its own knowledge decays.

Every one of these flaws is an active research area with published papers. Building a system that addresses them — even at small scale — is a genuinely valuable engineering and learning project, and the resulting artifact is something very few engineers have ever built.

## 1.3 Design philosophy

Five principles govern every decision in this plan:

1. **Never silently unsafe.** A selector that skips a test which would have failed is far worse than no selector at all. Every optimization must come with an explicit, measurable risk bound.
2. **Every phase ships.** Phase 1 alone is useful. Do not build Phase 4 infrastructure before Phase 1 proves value.
3. **Deterministic core, probabilistic shell.** The trace-matching core is a pure function: same inputs, same selection. ML wraps around it, never inside it.
4. **Measure everything, trust nothing.** Every selection decision is logged with its justification. Every skipped test is a hypothesis to be audited.
5. **Boring technology.** SQLite before Postgres, Postgres before a data lake, logistic regression before neural networks. Complexity is added only when measurement demands it.

## 1.4 What this project is not

- **Not a test runner.** We orchestrate `pytest`, we do not replace it.
- **Not a flaky-test fixer.** We detect and model flakiness; fixing tests is out of scope.
- **Not a general CI platform.** We produce a test list and an exit code; how CI consumes that is CI's business.

---

# 2. Background: How Test Selection Works

## 2.1 The core data structure: the test-to-code map

The entire system rests on one inverted index. During a *recording run*, we execute the full test suite with coverage instrumentation enabled, capturing **per-test** (not aggregate) coverage:

```
test_login_happy_path     →  auth/views.py:L10-L45, auth/models.py:L22, db/connection.py:L88
test_login_bad_password   →  auth/views.py:L10-L38, auth/models.py:L22
test_checkout_flow        →  cart/views.py:L100-L210, payments/stripe.py:L50-L120, ...
```

Inverted, this gives us the selection index:

```
auth/views.py:L10-L45   →  {test_login_happy_path, test_login_bad_password}
payments/stripe.py:L50  →  {test_checkout_flow}
```

Selection is then set intersection:

```
selected_tests = ⋃ { tests_covering(region) : region ∈ changed_regions(diff) }
```

This is the entire deterministic core. Everything else in this document — granularity, noise handling, ML, scale — exists to make this core *finer*, *more trustworthy*, *smarter*, and *bigger*.

## 2.2 Safety taxonomy: the vocabulary of selection errors

Every test-selection system makes two kinds of errors, and the literature names them precisely:

- **False skip (unsafe, catastrophic):** a test that *would have failed* on the new code was not selected. This is the error that lets regressions ship. Rate to target: **< 0.1%**, ideally measured as "regressions missed per 1,000 commits."
- **False selection (safe, wasteful):** a test that could not have been affected was selected anyway. This costs only compute. File-level MVP selectors have false-selection rates of 30–70%.

The entire arc of this project is: **hold false-skip rate at ~zero while driving false-selection rate down.** Granularity (Phase 2) and ML (Phase 4) both attack false selection; noise handling (Phase 3) defends false skips.

## 2.3 Where traces come from

Three mechanisms, in increasing order of fidelity and cost:

| Mechanism | Granularity | Overhead | Cross-language? |
|---|---|---|---|
| Coverage tools (`coverage.py`, JaCoCo, Istanbul) | Line / statement | 5–30% | No (per-language) |
| Custom runtime instrumentation (bytecode agents, `sys.settrace`/`sys.monitoring`) | Method / branch | 10–50% | No |
| Static analysis (call graphs, dependency parsing) | Approximate | ~0% at runtime | Partially |

The research consensus (embodied by Ekstazi, HyRTS, and STARTS) is that **pure dynamic tracing is the practical sweet spot**: static analysis alone over-approximates wildly (everything depends on `Object`/`str`), while dynamic tracing captures exactly what actually ran. We will use dynamic traces as ground truth and add static analysis in Phase 2 only as a *supplement* for known blind spots.

## 2.4 The known blind spots of dynamic traces

Any honest design must enumerate what traces *cannot* see. A test can be affected by a change without executing any changed line:

1. **Configuration and data files** — YAML, JSON, `.env`, SQL migrations, templates. Not code, so no line coverage exists. *Mitigation: treat non-code files as first-class traceable entities via I/O interception (Phase 2).*
2. **Reflection / dynamic dispatch** — `getattr`, dependency injection, plugins loaded by name. The trace shows the *executed* path, which is fine for selection, but a *renamed* target can break a test whose trace never mentions the renamed string. *Mitigation: conservative rules for renames/deletes (Phase 1) and static string-reference scanning (Phase 2).*
3. **Transitive environment** — the Python interpreter version, installed package versions, OS. *Mitigation: environment fingerprint in the trace record; any fingerprint change invalidates selection and forces a full run.*
4. **Test-to-test dependencies** — test B passes only if test A ran first (shared state, ordering). Selection that drops A can break B. *Mitigation: this is really a test-isolation bug; we detect and quarantine such tests in Phase 3.*
5. **Deleted code** — if a change *deletes* a function, no test's trace contains "the absence of that function," but tests may fail. *Mitigation: deletions of covered regions always select the covering tests; deletions of *anything referenced anywhere* trigger conservative selection.*

This list is the engineering translation of the academic term **unsoundness**. The papers cited in Section 15 measure these effects rigorously; our job is to handle each one with an explicit, logged, conservative rule.

## 2.5 The ML framing (preview of Phase 4)

Meta's formulation, which we adopt in Phase 4:

> Given a change C and a test T, predict P(T fails | C). Select all tests with probability above threshold τ. Tune τ to trade compute for risk.

This reframing is powerful because it subsumes the deterministic rule: "trace overlap" becomes simply the single most important *feature* among many (test's historical pass rate, change size, module distance, author history). It also creates the hard problems discussed in Section 9: class imbalance, distribution shift, and the exploration problem.

---

# 3. Goals, Non-Goals, and Success Metrics

## 3.1 Goals

| # | Goal | Metric | Target |
|---|---|---|---|
| G1 | Reduce CI test time | Median wall-clock reduction on real changes | ≥ 70% |
| G2 | Never silently miss regressions | False-skip rate (audited) | ≤ 0.1% of commits, every miss post-mortemed |
| G3 | Fast selection decision | Time from `git diff` to test list | < 2 s local, < 500 ms server |
| G4 | Fine granularity | False-selection rate | ≤ 25% (Phase 2+), ≤ 10% (Phase 4) |
| G5 | Self-monitoring | % of selection decisions with logged justification | 100% |
| G6 | Graceful degradation | Behavior when traces are stale/missing | Always falls back to full run, loudly |

## 3.2 Non-goals

- Supporting more than one language in v1 (Python chosen; the architecture is language-agnostic so a second language is a port, not a redesign).
- Zero false-skips at all costs — that is equivalent to "run everything." We manage risk, we do not deny it.
- Replacing CI. We emit a test list and integrate via exit codes and files.
- Perfect flakiness fixes. We quarantine and model; humans fix.

## 3.3 The audit loop (how we *know* our metrics)

Metrics G1–G4 are meaningless without ground truth, so the system includes a permanent **audit mode** from Phase 1 onward:

- A configurable fraction of CI runs (start: 10%) ignore the selector and run the **full suite**, recording what the selector *would have* selected.
- Every regression found by the full run but not by the selection is a **false skip** and triggers a mandatory post-mortem: which rule failed, which blind spot (Section 2.4) was hit, what rule changes.
- Audit data feeds the ML training set in Phase 4 and the risk-bound calculations in Phase 3.

This loop is not optional and never gets turned off. It is the project's scientific instrument.

---

# 4. System Architecture Overview

## 4.1 Component diagram

```
                        ┌──────────────────────────────┐
                        │         CI / Developer        │
                        └──────────────┬───────────────┘
                                       │
        ┌──────────────────────────────┼──────────────────────────────┐
        │                              │                              │
        ▼                              ▼                              ▼
┌───────────────┐            ┌─────────────────┐            ┌─────────────────┐
│   RECORDER     │            │    SELECTOR     │            │     AUDITOR     │
│                │            │                 │            │                 │
│ Runs suite     │            │ git diff →      │            │ Samples runs,   │
│ under per-test │            │ changed regions │            │ compares sel.   │
│ coverage,      │            │ → trace lookup  │            │ vs full run,    │
│ emits traces   │            │ → test list     │            │ logs misses     │
└───────┬────────┘            └────────┬────────┘            └────────┬────────┘
        │                              │                              │
        ▼                              ▼                              ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                          TRACE STORE                                      │
│  traces (test_id, commit, region, env_fingerprint, timestamp)            │
│  outcomes (test_id, commit, pass/fail/flaky, duration)                    │
│  audit_log (commit, selected, actual_failures, misses)                    │
│                                                                           │
│  Phase 1–3: SQLite file      Phase 4: Postgres      Phase 5: columnar    │
└──────────────────────────────────────────────────────────────────────────┘
                                       ▲
                                       │
                        ┌──────────────┴───────────────┐
                        │        PREDICTOR (Phase 4)    │
                        │  features → P(fail | change)  │
                        │  trains on outcomes + audit   │
                        └──────────────────────────────┘
```

## 4.2 Data flow: a change goes through the system

1. Developer pushes commit `c` (diff vs. base `b`).
2. **Selector** computes changed regions: files, then line ranges, then (Phase 2+) enclosing method symbols.
3. **Selector** queries the Trace Store: *"which tests have traces covering any changed region, at commit `b` or compatible ancestors?"*
4. Selection policy applied:
   - Phase 1–3: pure trace overlap + conservative rules (config files, deletions, renames, env changes → widen selection).
   - Phase 4+: ML re-ranks; tests below risk threshold τ may be *deselected even with trace overlap* (this is the aggressive mode; conservative mode never does this).
5. Test list emitted (file/line format understood by `pytest --co`-style tooling, plus a human-readable justification report).
6. CI runs selected tests; results and timings are recorded back to the Trace Store as **outcomes**.
7. On audit runs, the full suite runs and the Auditor records the counterfactual: *what would selection have missed?*

## 4.3 Repository layout (target state)

```
tbs/
├── pyproject.toml
├── README.md
├── PLAN.md                      ← this document
├── src/tbs/
│   ├── cli.py                   ← `tbs record|select|run|audit|stats`
│   ├── recorder/
│   │   ├── runner.py            ← orchestrates pytest under coverage
│   │   ├── pytest_plugin.py     ← per-test coverage capture
│   │   └── normalize.py         ← path/line normalization
│   ├── store/
│   │   ├── schema.sql
│   │   ├── db.py                ← storage interface (SQLite → Postgres)
│   │   └── queries.py
│   ├── diff/
│   │   ├── git_diff.py          ← changed-line extraction
│   │   ├── symbols.py           ← Phase 2: line range → enclosing symbol
│   │   └── classify.py          ← code vs config vs data vs unknown
│   ├── select/
│   │   ├── engine.py            ← core intersection logic
│   │   ├── policy.py            ← conservative rules, blind-spot handling
│   │   └── explain.py           ← justification generation
│   ├── audit/
│   │   ├── sampler.py
│   │   └── postmortem.py
│   ├── flaky/                   ← Phase 3
│   │   ├── detector.py
│   │   └── model.py
│   ├── predict/                 ← Phase 4
│   │   ├── features.py
│   │   ├── train.py
│   │   └── serve.py
│   └── report/
│       └── stats.py
└── tests/
    ├── unit/
    ├── integration/             ← end-to-end on fixture repos
    └── fixtures/
        └── demo_project/        ← a small real project with known regressions
```

## 4.4 Key interface decisions (make these now, regret less later)

- **Trace record format is versioned from day one** (`"schema_version": 2`). Traces outlive code; migrations must be possible.
- **Storage behind an interface.** `TraceStore` is a Python ABC with `put_trace`, `get_tests_for_regions`, `put_outcome`, `get_outcomes`. SQLite implements it in Phase 1; nothing above the interface changes when Postgres replaces it in Phase 4.
- **Selection output is a pure function** of `(diff, traces, policy_config)`. No hidden state. This makes replay evaluation (Section 11) trivial.
- **Every decision is explainable.** `tbs select --explain` prints, per selected test, the exact changed region that caused selection, and per skipped test, the policy rule that allowed skipping.

---

# 5. Phase 0: Foundations and Environment Setup

**Duration: 2–4 days. Deliverable: a repo, a fixture project, and a definition of "changed lines" that works.**

Phase 0 exists to remove every excuse for stalling in Phase 1. Do not skip it; most failed attempts at this kind of tool die from an unrepresentative testbed and a sloppy diff definition.

## Step 0.1 — Repository and tooling

```bash
mkdir tbs && cd tbs
python -m venv .venv && source .venv/bin/activate
pip install pytest coverage pytest-cov click rich gitpython
pip install pytest-randomly hypothesis   # for our own tests
```

- Use `src/` layout from the start (`src/tbs/...`). It prevents the classic "imports work locally, break when installed" bug.
- Set up `pyproject.toml` with entry point `tbs = tbs.cli:main`.
- Add `ruff` + `mypy` config. This project will be data-structure-heavy; type annotations pay for themselves by Phase 3.

## Step 0.2 — Build the fixture project (critical, do not skimp)

You need a *real* codebase with *real* tests and *planted regressions* to develop against. A toy with 3 tests teaches you nothing.

Create `tests/fixtures/demo_project/`: a small Flask or FastAPI app (~1,500 lines) with:

- 5 modules (auth, cart, payments, inventory, notifications) with **realistic coupling**: payments imports from cart; notifications is imported by everything; a shared `db.py`.
- ~40 pytest tests with **varying blast radii**: some unit tests touching one module, some integration tests touching five.
- **10 planted "regression commits"** on a git branch, each a realistic breaking change:
  - 3 that break exactly the tests a good selector would pick (e.g., change a discount calculation → cart tests fail)
  - 2 that break a *distant* test through a non-obvious dependency (e.g., change a string constant that a notification template test asserts on)
  - 2 that touch config files (`.env.example`, a YAML settings file)
  - 2 that delete/rename a function
  - 1 that changes a widely-imported utility (should select nearly everything — tests that your selector doesn't under-select)
- These 10 commits become your permanent regression benchmark. **Every phase must pass all 10 before merging.**

Also clone one real open-source project (suggestion: `requests` or `flask` itself — small, well-tested) as a secondary testbed. Synthetic fixtures teach correctness; real projects teach pain.

## Step 0.3 — Define "changed regions" precisely

Write `src/tbs/diff/git_diff.py` now, before any recording, because the trace format must match it.

Requirements:

1. Parse `git diff --unified=0 base..head` output into `{file_path: [(start_line, end_line), ...]}`. Zero-context diffs give exact changed lines.
2. **Classify each changed file** (this classification drives Phase 1's conservative policy):
   - `code` — `.py` under source roots
   - `test_code` — `.py` under test roots (a changed test always selects itself)
   - `config` — `.yaml/.yml/.toml/.ini/.env*`, `pyproject.toml`, `setup.cfg`
   - `data` — `.json/.csv/.sql`, fixtures directories
   - `unknown` — everything else
3. **Detect deletions and renames** (`git diff --diff-filter=DR --name-status`). These get special handling in policy.
4. Normalize paths: repo-relative, POSIX separators, symlink-resolved. *Path normalization bugs are the #1 source of silent false-skips in tools like this. Write property tests: any path pytest reports must round-trip through your normalizer.*

**Exit criteria for Phase 0:** `tbs diff base..head --json` prints a correct classified region map for all 10 planted regression commits, verified by hand.

---

# 6. Phase 1: The MVP — File-Level Coverage-Based Selector

**Duration: 2–3 weeks. Deliverable: `tbs record` / `tbs select` / `tbs run` working on the fixture project and one real project, passing all 10 planted regressions, with an audit log.**

## Step 1.1 — Per-test coverage capture (the recorder's heart)

The hard part of recording is **per-test** coverage: aggregate coverage (what `pytest --cov` gives you) is useless — you need to know which *individual test* touched which lines.

Three implementation options, in order of preference:

**Option A (recommended): a pytest plugin using `coverage.Coverage` with contexts.**
`coverage.py` supports "dynamic contexts" — tag each measurement with a context string. Write a plugin (`src/tbs/recorder/pytest_plugin.py`):

```python
import coverage, pytest

_cov = None

@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    global _cov
    if _cov is None:
        _cov = coverage.Coverage(branch=False, context_switch="test")
        _cov.start()
    _cov.switch_context(item.nodeid)   # e.g. "tests/test_cart.py::test_discount"

@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item):
    if _cov is not None:
        _cov.switch_context("")        # untag between tests

def pytest_sessionfinish(session):
    if _cov is not None:
        _cov.stop()
        _cov.save()                    # writes .coverage with per-test contexts
```

Then read the `.coverage` SQLite database directly (coverage.py's format is documented SQLite) and extract `{context (test nodeid) → {file → set(lines)}}`.

Caveats you will hit (plan for them):
- `pytest-xdist` runs tests in worker processes — each worker writes its own `.coverage.*` file. Handle combination explicitly; do **not** use `coverage combine` blindly because it merges contexts. Test with `-n 4` from day one.
- Subprocesses spawned by tests (e.g., tests that shell out) are invisible to in-process coverage. Document this as a known blind spot; Phase 2's env fingerprint partially covers it.
- Conftest imports and collection-time code run *before* any test context — attribute them to a pseudo-test `__collection__` and treat any change there as "select everything."

**Option B:** run each test in a separate process (`pytest --co -q` to enumerate, then N runs with individual coverage files). Simple, correct, brutally slow (N × startup cost). Acceptable as a fallback for projects where Option A misbehaves, and useful as a *correctness oracle* to validate Option A on small projects.

**Option C:** `sys.monitoring` (Python 3.12+) direct instrumentation. More control, more work. This is the Phase 2 path for method-level granularity; skip for now.

## Step 1.2 — The trace record format

Freeze this format (versioned) in `src/tbs/store/schema.sql`. Even the SQLite MVP stores JSON blobs per test so the schema survives to Phase 5:

```json
{
  "schema_version": 1,
  "commit": "a1b2c3d...",
  "recorded_at": "2026-12-03T10:00:00Z",
  "env_fingerprint": "py3.12.1+lockfile:a94f...",
  "duration_ms_total": 81234,
  "tests": {
    "tests/test_cart.py::test_discount": {
      "outcome": "passed",
      "duration_ms": 143,
      "coverage": {
        "src/app/cart.py": [10, 11, 12, 18, 19, 44],
        "src/app/db.py": [5, 6]
      }
    }
  }
}
```

Design decisions and why:

- **Store line sets, not ranges.** Ranges compress better but line sets make intersection trivial and debugging legible. Compression is a Phase 5 problem.
- **Include outcome and duration now.** Phase 3 (flakiness) and Phase 4 (ML) need history; recording it from day one means you'll have months of data when you get there. *This is the single highest-leverage decision in the plan.*
- **Env fingerprint = interpreter version + hash of lockfile.** Any mismatch at selection time → full run. Cheap insurance against the entire "transitive environment" blind spot.
- **Store against the commit hash**, and record the full first-parent history in the store so the selector can answer "what is the most recent trace for test T at or before commit B?"

## Step 1.3 — The Trace Store (SQLite implementation)

Tables:

```sql
CREATE TABLE traces (
    commit_hash   TEXT NOT NULL,
    test_id       TEXT NOT NULL,        -- pytest nodeid
    file_path     TEXT NOT NULL,
    lines         BLOB NOT NULL,        -- packed sorted int array or JSON
    env_fingerprint TEXT NOT NULL,
    recorded_at   TIMESTAMP NOT NULL,
    PRIMARY KEY (commit_hash, test_id, file_path)
);
CREATE INDEX idx_traces_file ON traces(file_path);

CREATE TABLE outcomes (
    commit_hash TEXT NOT NULL,
    test_id     TEXT NOT NULL,
    outcome     TEXT NOT NULL,          -- passed|failed|error|skipped
    duration_ms INTEGER,
    recorded_at TIMESTAMP NOT NULL
);

CREATE TABLE audit_log (
    commit_hash TEXT NOT NULL,
    selected    TEXT NOT NULL,          -- JSON list
    full_run_failures TEXT NOT NULL,    -- JSON list
    missed      TEXT NOT NULL,          -- false skips: in failures, not selected
    recorded_at TIMESTAMP NOT NULL
);
```

The query that matters — "which tests touched any of these files?" (Phase 1 is file-level; lines are stored but not yet used for selection):

```sql
SELECT DISTINCT test_id FROM traces
WHERE commit_hash = :nearest_ancestor AND file_path IN (:changed_files);
```

**"Nearest ancestor" logic:** traces are recorded on `main` after each merge (and/or nightly). At selection time, walk back from the diff base through first-parent history until a commit with a trace snapshot exists. If none exists within N=50 commits, fall back to full run. Write this walk carefully — it is where staleness bugs live.

## Step 1.4 — The selection engine and conservative policy

`src/tbs/select/engine.py` — pure function:

```python
def select(diff: DiffResult, store: TraceStore, policy: Policy) -> Selection:
    ...
```

Policy rules, in order. **Each rule that fires must be logged into the explanation.**

1. `test_code` changed → select that test file's tests (a changed test must run).
2. `config` / `data` / `unknown` file changed → **conservative mode**: select all tests whose traces include a read of that file *if* Phase 2 I/O tracking exists; for Phase 1, select **all tests** (you don't know who reads config). Yes, this is expensive. It is also the difference between a toy and a tool. (Refined in Phase 2 to per-file dependency.)
3. File deleted or renamed → select all tests that covered that file at the ancestor commit, **plus** all tests that cover any file that imported it (Phase 1 approximation: all tests covering files in the same package).
4. Env fingerprint mismatch or no trace snapshot found → full run, exit code signaling why.
5. Otherwise → trace-overlap selection at file level.
6. Always append a **canary set**: a small random sample (default 5%) of *unselected* tests, run anyway. Canaries are your continuous false-skip detector between formal audits, and in Phase 4 they become your exploration data. Non-negotiable.

Output format: newline-separated pytest node IDs to stdout, plus `--explain` human report and `--json` for CI. Text stdout is only a node-ID stream: a full-run fallback intentionally emits no IDs, so never interpret empty output as “run nothing.” Use `tbs run` for execution, or inspect `full_run` in `tbs select --json` and invoke bare pytest when it is true.

## Step 1.5 — `tbs run` and CI integration

- `tbs run` = `tbs select` → invoke `pytest` with exactly those node IDs → record outcomes to the store → exit with pytest's code.
- Add `--record-if-main`: in CI, if the current commit is on the main branch, run the full suite *and* record a fresh trace snapshot (this is how snapshots stay fresh — every merge refreshes them).
- Document the GitHub Actions recipe: PR job runs `tbs run`; post-merge job on main runs `tbs run --record-if-main`; nightly job runs audit mode.

## Step 1.6 — Test the selector itself

Your tool's own test suite needs:

- **Unit tests** for diff parsing (feed it hand-crafted `git diff` outputs including renames, binary files, mode changes, empty diffs).
- **Property tests** (hypothesis): random line sets → intersection logic; random paths → normalizer round-trip.
- **Integration tests**: script that checks out each of the 10 planted regression commits in the fixture repo, runs `tbs select`, and asserts the known-failing test is **in** the selection. This is your CI gate forever.
- **A determinism test**: same commit + same store → byte-identical selection output.

## Step 1.7 — Phase 1 retrospective checklist

Before starting Phase 2, answer in writing (in the repo, `docs/phase1-retro.md`):

- False-selection rate on the fixture and real projects (selected / total vs. actually-affected / total). Expect 40–70% waste at file level. This number justifies Phase 2.
- Recording overhead measured (suite time with vs. without per-test coverage). Expect 1.3–2×. If worse, investigate xdist interplay.
- Any of the 10 planted regressions missed? If yes — **stop, post-mortem, fix the rule, add a fixture commit reproducing it.** Never proceed to the next phase with a known false-skip.

---

# 7. Phase 2: Method-Level Granularity

**Duration: 3–5 weeks. Deliverable: selection at function/method granularity, config-file dependency tracking, false-selection rate halved versus Phase 1, all 10 planted regressions still caught.**

Phase 1's waste comes from over-selection: change one function in a large file and every test that ever touched that file runs. Phase 2 makes both sides of the intersection finer: *changed regions* become symbol-precise, and *traces* become symbol-precise. It also closes the config-file blind spot, the biggest source of Phase 1's conservative full-runs.

## Step 2.1 — Map changed lines to changed symbols

New module `src/tbs/diff/symbols.py`:

1. Parse each changed Python file with the `ast` module (parse the **new** version from the working tree, and the **old** version via `git show base:path`).
2. Build a symbol table: for every function/method, its qualified name (`Class.method`), line span, and a **hash of its AST dump** (`ast.dump(node)` hashed — immune to comment/whitespace changes, sensitive to real logic changes).
3. Compare old and new symbol tables to produce a semantic change set:
   - `modified(symbol)` — AST hash differs
   - `added(symbol)` — new
   - `deleted(symbol)` — gone
   - `moved(symbol)` — same AST hash, different location (refactor; usually safe)
   - `module_level_changed` — imports, constants, class bases, decorators changed → treat as "whole file changed" (module-level code affects everything in the file)

Why AST-hash instead of line-diff-inside-span: a change to lines 10–12 might only reformat; an AST-hash comparison tells you *semantically* nothing changed → select nothing. Conversely, a decorator change on line 5 changes the meaning of the function below it — the line diff shows one line, the AST hash of the decorated def catches it. This single technique eliminates a large class of both false-selections and false-skips, and it is cheap (parsing is milliseconds).

Edge cases to handle explicitly (each gets a test):
- Syntax error in the new version → the change is definitely broken; select tests covering the file (they'll fail, correctly).
- Nested functions / closures — treat as part of the enclosing top-level symbol.
- Class-level attribute changes → treat the class as the symbol.
- `__init__.py` changes → usually re-exports; treat as module-level change.

## Step 2.2 — Symbol-level traces

Now traces must record *which symbols* each test executed, not just which lines.

Two options:

**Option A (pragmatic, recommended): derive symbols from line coverage.** Keep the Phase 1 recorder unchanged; at *ingestion* time, map each covered line to its enclosing symbol using the same AST symbol table (built at the recorded commit). Line→symbol mapping is a pure function of the source at that commit, so this adds zero runtime overhead. Lines not inside any symbol (module level) map to `<module>`.

**Option B (higher fidelity): `sys.monitoring` call events (Python 3.12+).** Register a `CALL` callback that records `(code_object.co_qualname, co_filename)` per test context. This captures *execution* of symbols rather than *line coverage within* symbols, catching cases where a symbol is entered but its covered lines are all in a shared early-return path. Cost: moderate overhead, 3.12+ only. 

**Recommendation:** ship Option A, prototype Option B, measure the selection difference on the fixture project. If B's finer granularity doesn't change selections meaningfully (<5% delta), stay on A — the literature (HyRTS) suggests diminishing returns here, and A keeps you version-agnostic.

Storage change: `traces.lines` becomes `traces.symbols` — `{file: [symbol_names]}` — while keeping lines for debugging. Selection query becomes: tests whose symbol set intersects the changed-symbol set, with `<module>` treated as "the whole file."

## Step 2.3 — The semantic selection policy (v2)

```
changed symbols S = semantic_diff(base, head)
if any module_level_changed(f):      select tests covering ANY symbol of f
else:                                select tests covering any symbol in S
plus: deleted symbols → also select tests covering importers of that module
plus: all Phase 1 conservative rules unchanged
```

Add to the fixture project: **5 new planted commits** that specifically distinguish symbol-level from file-level (e.g., change an unused-by-most-tests helper in a big module). Assert: selection shrinks versus Phase 1 *and* the failing test is still selected.

## Step 2.4 — Config/data file dependency tracking

Phase 1 selects *everything* on config changes — correct but wasteful. Close it with I/O interception in the recorder:

1. In the pytest plugin, monkeypatch `builtins.open` (plus `pathlib.Path.open/read_text/read_bytes` and, if used, `yaml.load`-adjacent file entry points) during each test's context. Record repo-relative paths of files **read**.
2. Store as a parallel trace type: `file_deps (test_id, data_file_path, commit)`.
3. Policy v2 for config/data changes: select tests with a recorded dependency on the changed file, **plus** all tests if the file is `.env*` or the settings module (these can be read by framework machinery before test code runs — stay conservative there).

Known limitation to document: dependencies established at import/collection time (module-level `SETTINGS = load("config.yaml")`) are attributed to `__collection__`, so config changes touching those still widen broadly. That's honest conservatism, and Phase 4's ML layer will learn to shrink it safely.

## Step 2.5 — Import-graph supplement for deletions and renames

Build a cheap static import graph per commit (walk AST `Import`/`ImportFrom` nodes; resolve to repo modules; ignore third-party). Use it **only** for the dangerous cases:

- Symbol deleted/renamed → select traces covering the symbol **∪** tests covering any module in the deleted module's transitive *importer* set (bounded: depth ≤ 3, to avoid selecting everything through `db.py`).
- Measure on fixtures: does the import graph catch the "renamed string constant" style regressions that traces miss? Record findings in `docs/phase2-retro.md` — this is your first direct experience with the static/dynamic hybrid trade-off that STARTS and HyRTS explore.

## Step 2.6 — Phase 2 exit criteria

- All 15 planted regressions caught (10 original + 5 new).
- False-selection rate on fixture + real project: report the number; target ≤ 50% reduction vs. Phase 1.
- Recording overhead unchanged (Option A) or measured (Option B).
- `docs/phase2-retro.md` written, including at least one discovered unsoundness case and its rule.

---

# 8. Phase 3: Handling Noise and Flakiness

**Duration: 3–4 weeks. Deliverable: trace-stability measurement, flaky-test quarantine list, statistical risk bound on selection, canary/audit data pipeline feeding a queryable dashboard.**

Until now we've pretended traces and outcomes are ground truth. They are not. Phase 3 measures the noise, then builds defenses. This phase is where the project becomes *scientifically* interesting — you will produce real empirical data about a real codebase, of the kind papers are written about.

## Step 3.1 — Measure trace non-determinism (do this first; it changes everything)

Experiment: record traces for the **same commit, 10 times** (fixture project + real project), then compute, per test:

- **Jaccard similarity** of symbol sets across runs: `|A∩B| / |A∪B|` averaged over all pairs.
- **Volatile symbol set**: symbols covered in some runs but not others.

Expected findings (from the literature and from experience): most tests are perfectly stable (Jaccard = 1.0); a meaningful minority (5–15%) are volatile due to dict/set iteration order affecting code paths, timing-dependent branches, random seeds, retry logic, and cache state.

Defenses, in policy:

1. **Union traces**: the stored trace for a test is the *union* of its last K=3 recording runs' symbol sets. Union is the sound direction — it can only over-select.
2. **Volatile-test flag**: tests whose Jaccard < 0.9 get flagged; their traces are always unioned and they are excluded from any future ML *deselection* (Phase 4) — you cannot safely skip a test whose dependencies are unstable.
3. Store per-run traces (not just the union) so the volatility metric stays computable over time.

## Step 3.2 — Flaky test detection and quarantine

Build `src/tbs/flaky/detector.py` on top of the `outcomes` table you've been filling since Phase 1:

- **Definition**: a test is flaky if, within a sliding window of N=50 outcomes on the same branch, it has both passes and failures **with no intervening code change to its traced symbols** (use your Phase 2 symbol data — this is much sharper than the naive "passed then failed" heuristic, and is essentially the DeFlaker insight: if nothing the test depends on changed, a status flip is flakiness).
- **Flakiness score**: `flips / opportunities`, exposed via `tbs stats --flaky`.
- **Quarantine policy**: flaky tests are (a) always selected if trace-relevant (never skipped — a flaky test failing on your change might be a real regression), (b) run with `--reruns`-style retry in CI so their noise doesn't block merges, (c) reported weekly. Selection soundness and CI-signal quality are separate problems; the quarantine handles the second without compromising the first.

## Step 3.3 — The statistical risk bound

Formalize what "safe" means. Define, per audit window (e.g., 1,000 commits):

- `misses` = audited false skips (from the audit pipeline)
- Report the **95% confidence upper bound** on the false-skip rate using the rule of three / Clopper–Pearson: with 0 misses in 1,000 audited commits, the upper bound is ≈ 0.3%; you need ~3,000 clean audited commits to claim ≤ 0.1%.

Implement `tbs stats --risk` printing exactly this, with the raw counts. This turns G2 from a hope into a measured, statistically honest number, and it forces the right conversation when a miss occurs: the bound resets, the post-mortem explains why, the policy gains a rule.

## Step 3.4 — Canary promotion

Phase 1's 5% canaries now become a structured data source:

- Every canary run records `(commit, test, was_selected=false, outcome)`.
- A canary **failure** is a suspected false skip → automatic full-suite rerun on that commit to confirm → if confirmed, post-mortem workflow (Step 12.3) triggers.
- Canary pass-rates per test feed Phase 4's features ("this test almost never fails when skipped").

## Step 3.5 — The dashboard

`tbs stats` grows into a real report (rich/text first, HTML later): selection rate over time, false-selection estimate (from audits), canary findings, flaky leaderboard, trace volatility leaderboard, recording overhead. **This dashboard is how you prove — to yourself or anyone else — that the system works.** Every subsequent phase is judged by moving these numbers.

## Step 3.6 — Phase 3 exit criteria

- Trace-stability report committed to `docs/trace-stability.md` with real numbers.
- ≥ 3 flaky tests found and quarantined on the real testbed (if you find zero, your detector is broken — real projects always have some; the fixture project should get 2 *deliberately* planted flaky tests to validate the detector).
- `tbs stats --risk` produces a defensible bound from ≥ 200 audited commits.
- All 15 planted regressions still caught.

---

# 9. Phase 4: ML-Based Predictive Selection

**Duration: 6–10 weeks (plus mandatory data-accumulation wall-clock time). Deliverable: a failure-probability model with calibrated thresholds, evaluated by full historical replay, running in shadow mode, promotable to active mode by config flag.**

This is the research-grade centerpiece. Everything before this phase builds the dataset it needs: months of `(commit, test, selected?, outcome, traces, features)` records. **Prerequisite: at least 2–3 months of accumulated outcome history and ≥ 100 real commits with audit data. Do not start Phase 4 before the data exists — an ML phase on 20 commits is theater.**

## Step 4.1 — Frame the problem correctly

We predict, for each candidate pair (change C, test T):

> P(T fails when run on C's code)

Then selection = { T : P ≥ τ }, where τ is a **risk budget knob**, not a magic constant:

- Conservative mode (default): τ applies **only to deselecting tests with trace overlap**. Tests without overlap are never selected by the model (the deterministic core remains the floor of safety). This mode can only shrink Phase 2's over-selection — it structurally cannot create new false-skip categories beyond model error on trace-overlapping tests, which we bound empirically.
- Aggressive mode (research/experimental): the model may also *add* tests without trace overlap (catching blind-spot dependencies the traces missed — the model learns "tests like this historically fail when config X changes even without traced reads").

Start in conservative mode. Aggressive mode is a paper-worthy experiment, not a default.

## Step 4.2 — Feature engineering (`src/tbs/predict/features.py`)

Features for pair (C, T), all computable from data you already store:

**Trace/dependency features (strongest):**
- `trace_overlap`: any symbol overlap (bool) — will dominate; that's fine
- `overlap_ratio`: |T's symbols ∩ changed symbols| / |T's symbols|
- `min_import_distance`: graph distance from changed modules to T's covered modules (0 = direct)
- `touched_module_level`: change hit module-level code (bool)

**Change features:**
- `lines_added/removed`, `files_changed`, `symbols_modified/added/deleted`
- `is_config_change`, `is_delete_or_rename`, `module_level_changed` (bools)
- `author_change_entropy`: how spread across modules this author's changes usually are
- Diff text embedding (optional, later): small TF-IDF or embedding of the diff hunk; only if simpler features plateau

**Test features:**
- `historical_fail_rate` (windowed: 20/100 commits)
- `flakiness_score` (Phase 3)
- `trace_volatility` (Phase 3 Jaccard)
- `duration_ms_p50`
- `days_since_last_fail`
- `canary_fail_rate` — how often T failed when run as a canary (skipped by selector). **This is the exploration feature**: it's the only unbiased signal about T's behavior under changes the selector judged irrelevant.

**Interaction features:** `overlap × historical_fail_rate`, etc. — let a gradient-boosted model find these; don't hand-craft prematurely.

## Step 4.3 — Model choice: boring on purpose

- **Start: logistic regression** (interpretable coefficients — you can *read* why the model deselects something, which matters enormously for trust and debugging).
- **Then: gradient-boosted trees** (LightGBM/XGBoost) once logistic plateaus. Handle class imbalance with `scale_pos_weight` or focal-style weighting rather than naive oversampling.
- **Not:** neural networks. At your data scale (10⁴–10⁵ pairs), GBDTs win on tabular features, train in seconds, and don't add an ops burden. The Meta paper itself found a simple model sufficient at their scale.

## Step 4.4 — Labels and the two data pitfalls

Labels come from `outcomes` + `audit_log` + canaries. Two pitfalls deserve their own section because they silently invalidate naive efforts:

**Pitfall 1 — Selection bias (the feedback loop).** Your training data over-represents tests the selector already chose to run. Tests it skips are under-observed → the model never learns their failure modes → it skips them more confidently. **Defense: canary data is your unbiased sample.** Weight canary examples appropriately, and never let canary fraction drop below ~3% no matter how good metrics look. This is the exploration/exploitation trade-off from bandit literature, wearing a hard hat.

**Pitfall 2 — Label noise from flakiness.** A flaky test's failure is not a regression signal. **Defense:** label failures on quarantined-flaky tests as "flaky-fail" and either drop them or model them as a separate class. The DeFlaker-style symbol-change heuristic from Phase 3 gives you the classification.

## Step 4.5 — Evaluation by historical replay (the only evaluation that counts)

**Never** evaluate with random train/test splits — temporal correlation leaks the future into the past. Instead:

1. Sort commits by time. Train on commits [0, k), evaluate on [k, k+m), slide forward (walk-forward validation).
2. For each held-out commit, compute the selection the model *would have made* and score against actual recorded outcomes:
   - **Recall@regressions**: of all (commit, test) pairs where the test actually failed due to that commit (excluding flaky labels), what fraction did we select? Target: 100% minus audited ε.
   - **Selection rate**: fraction of suite selected. Target: meaningfully below Phase 2's rate.
   - **The operating curve**: plot recall vs. selection-rate across τ values. This curve — not any single number — is the deliverable. It is exactly the plot in the Meta paper, reproduced on your own data.
3. Build `src/tbs/predict/replay.py` as a first-class tool: `tbs replay --from <date> --to <date> --tau 0.001` prints the full curve. You will run this hundreds of times; make it fast and cacheable.

## Step 4.6 — Calibration and threshold selection

A model that outputs 0.01 for a pair that fails 10% of the time is worse than useless — your τ is meaningless. So:

- Calibrate probabilities (Platt scaling / isotonic) on a held-out time window; verify with reliability diagrams.
- Choose τ from the replay curve at your risk budget: e.g., the largest τ whose replayed false-skip rate ≤ 0.1% with margin.
- **Hard floor rule**: regardless of model output, never deselect a test that (a) is quarantined-flaky, (b) has trace volatility > threshold, (c) failed within the last 20 commits, or (d) covers a deleted symbol. The model prunes the *boring middle*, never the *suspicious edges*.

## Step 4.7 — Shadow mode, then promotion

- **Shadow mode (≥ 4 weeks):** the model runs on every real commit and logs its would-be selection, but the deterministic Phase 2/3 selector still decides what actually runs. `tbs stats` shows the divergence: every case where shadow and real selection differ, annotated with the actual outcome. You are looking for: *zero* cases where shadow would have skipped a real regression.
- **Promotion criteria (write them down before looking at data):** e.g., "4 weeks of shadow, ≥ 150 commits, 0 would-be misses, replayed selection-rate reduction ≥ 15% vs. deterministic." If met: enable conservative-mode deselection behind a config flag, keep canaries at 5%, keep audits at 10%, and keep the kill switch (`TBS_DISABLE_ML=1`) one env var away.
- **Demotion rule:** any confirmed false skip attributable to the model → automatic revert to deterministic mode + post-mortem. No debate.

## Step 4.8 — Phase 4 exit criteria

- Replay tooling reproduces the deterministic selector's historical behavior exactly (validates the harness).
- Operating curve published in `docs/phase4-replay.md` with honest numbers.
- Shadow-mode report: divergence analysis over ≥ 4 weeks.
- If promoted: 8 further weeks with false-skip bound still ≤ target and measurable selection-rate win. If not promoted: that's a *finding*, not a failure — document why (usually: deterministic selector already near-optimal on small projects; ML pays off with scale).

---

# 10. Phase 5: Distributed Trace Storage and Scale

**Duration: 4–6 weeks, and only when measurements demand it. Deliverable: Postgres (or columnar) storage behind the existing interface, incremental traces, sub-second selection queries at 10⁶+ trace rows.**

Phase 1's SQLite is genuinely fine up to roughly 10⁵–10⁶ trace rows (hundreds of tests × hundreds of commits). You'll feel the walls as: selection queries slowing, snapshot size growing linearly with history, and multiple machines wanting to record concurrently. This phase removes those walls. **Do not do it early** — every week spent on infrastructure before the data justifies it is a week not spent on selection quality.

## Step 5.1 — Move the store, keep the interface

- Implement `PostgresTraceStore` behind the Phase 1 ABC. The rest of the system must not change by a single line — if it does, the interface was leaky; fix the interface first.
- Schema: same tables, plus proper partitioning: `traces` partitioned by `commit_date` (or hash), `outcomes` likewise. Add `(file_path, symbol)` composite indexes for the hot selection query.
- Ingestion becomes a service endpoint (`POST /traces`) so CI workers and dev machines push concurrently. Add idempotency keys (commit_hash, test_id, run_id) — CI retries will double-submit.

## Step 5.2 — Incremental traces (the big storage win)

Full-suite trace snapshots every merge are O(suite size) per commit; history grows fast. Switch to **delta recording**:

- On each main-branch run, record traces **only for tests whose traced symbol sets changed** since their last snapshot (you can detect candidates cheaply: tests whose covered symbols include any symbol modified in recent commits, plus a random re-validation sample).
- Selection resolves a test's trace as "latest snapshot ≤ base commit" via a `test_trace_heads` materialized table mapping (test_id) → (latest commit, pointer). 
- Nightly full snapshot as compaction/verification: recompute deltas from scratch, diff against incremental state, alert on drift. (Incremental systems always eventually disagree with reality; the nightly reconcile is the honest fix.)

## Step 5.3 — Query performance work

The hot path — "tests covering symbols S at ancestor A" — must stay < 500 ms at scale:

- Precompute a per-commit **inverted index table**: `(commit, file, symbol) → test_ids[]` (array column or join table), built at ingestion, not at query time. Selection becomes one indexed lookup + array union.
- Cache the resolved selection for `(base, head)` pairs — CI retries and rebases re-ask the same question constantly.
- Load test with synthetic data: generate 10⁶ fake trace rows (script provided in `scripts/seed_scale.py`) and benchmark before/after each optimization. Numbers go in `docs/phase5-scale.md`.

## Step 5.4 — Multi-project and cross-machine concerns

- Namespacing: every row gains `project_id`; env fingerprints already isolate interpreter/dependency worlds.
- Clock skew: never order by client timestamps; order by git topology (first-parent position) and server receive time.
- Privacy/tenancy if ever multi-team: trace data reveals code structure; treat the store as source-code-adjacent for access control.

## Step 5.5 — Phase 5 exit criteria

- Selection p95 < 500 ms at 10⁶ trace rows (synthetic load test).
- Storage growth ≤ 20% of the naive full-snapshot scheme (measured).
- Zero interface changes leaked above `TraceStore`.

---

# 11. Evaluation Methodology

A test selector without rigorous evaluation is a liability generator. This section defines the three evaluation instruments used throughout the project; each was introduced in its phase, and here they are consolidated as the permanent measurement infrastructure.

## 11.1 Instrument 1: The planted-regression benchmark (correctness gate)

- **What:** the 15 fixture commits with known failure sets, plus every real false-skip ever found (each post-mortem adds a reproduction commit to the fixture).
- **When:** every CI run of `tbs` itself. Non-negotiable merge gate.
- **What it proves:** the selector's rules, as currently written, catch known failure shapes. It says nothing about unknown shapes — that is what instruments 2 and 3 are for.
- **Growth policy:** the benchmark only ever grows. A benchmark case is retired only if the underlying fixture code is removed.

## 11.2 Instrument 2: Continuous audit and canaries (field truth)

- **What:** 10% of CI runs execute the full suite and compare against the selection (audit); every selection includes ~5% random skipped tests (canaries).
- **What it measures:** the false-skip rate in the wild, with the Clopper–Pearson bound from Step 3.3. This is the only instrument that measures the errors you *don't* know about.
- **Costs and how to defend them:** audits cost full-suite compute 10% of the time — still an ~85% overall saving if selection saves 95%. When budget pressure comes (it will), reduce audit rate no lower than 2%; never zero.

## 11.3 Instrument 3: Historical replay (counterfactual laboratory)

- **What:** `tbs replay` re-runs the selection function (deterministic or ML) over any historical window and scores it against recorded outcomes.
- **What it's for:** every proposed policy change, feature, model, or threshold gets evaluated by replay *before* touching production behavior. This is your A/B test that doesn't risk production.
- **Known limitation — the counterfactual gap:** replay can only score tests whose outcomes were recorded. For tests that were skipped and not canaried in the original run, the historical outcome is unknown. Canary data bounds this gap; state the gap's size honestly in every replay report ("outcomes known for 87% of pairs").
- **Hygiene:** replay uses only data available *at the time* of each simulated decision (no future traces, no future flakiness scores). Enforce this in code with an `as_of_commit` parameter threaded through every store query — the single most important line of discipline in the whole ML effort.

## 11.4 The metrics that go on the wall

Reviewed weekly, in this order (order encodes priority — safety before speed):

1. **False skips this week** (target: 0) + running 95% confidence bound
2. **Selection rate** (selected/total, trend over time)
3. **Estimated wasted selection** (from audits: selected tests that couldn't have been affected)
4. **Wall-clock CI minutes saved** vs. full-suite baseline
5. **Trace freshness** (% of selections using a snapshot ≤ 10 commits old)
6. **Flaky quarantine size and trend**

---

# 12. Safety Mechanisms and Failure Modes

## 12.1 The fail-open doctrine

Every component has a defined degraded behavior, and every degradation is **toward running more tests**, never fewer:

| Failure | Behavior |
|---|---|
| Trace store unreachable | Full run, warning banner |
| No snapshot within 50 commits of base | Full run |
| Env fingerprint mismatch | Full run |
| Diff parsing error / merge conflict markers | Full run |
| Recorder crash during a run | Snapshot not written; next selection uses older snapshot; alert |
| ML model file missing/corrupt | Deterministic mode silently (log loudly) |
| Replay/audit pipeline broken | **Block promotion of any policy change** until fixed |

Implement this as a single `fallback(reason)` path so that adding new failure modes is adding new reasons, not new logic.

## 12.2 Kill switches

- `TBS_DISABLE=1` — env var, full run always. Documented in the README's first paragraph.
- `TBS_DISABLE_ML=1` — deterministic mode.
- Config-level `mode = off | shadow | conservative | aggressive` with the *default in code* being the safest shipped value.

## 12.3 The post-mortem protocol (run on every confirmed false skip)

1. **Reproduce:** check out the commit, run the selector, confirm the miss.
2. **Classify** against the blind-spot taxonomy (Section 2.4): which category? Or a new one? (A new category is a significant finding — write it up.)
3. **Fix with a rule, not a hope:** every fix lands as (a) a policy change, (b) a fixture regression commit reproducing the miss, (c) a note in `docs/postmortems/NNNN-slug.md`.
4. **Reset the risk bound** (Step 3.3) and note the reset in the dashboard.

The post-mortem log is, cumulatively, the most valuable document in the repository: it is the empirical map of where trace-based selection breaks.

## 12.4 Threat model honesty

Things this system deliberately does **not** defend against, stated plainly: malicious code crafted to evade coverage (irrelevant for honest development, relevant if you ever gate untrusted contributions — then always full-run), hardware/OS nondeterminism beyond env fingerprints, and test-order dependencies that only manifest under specific sharding (partially mitigated by `pytest-randomly` in the audit runs, which surfaces order-dependence as flakiness for quarantine).

---

# 13. Timeline and Milestones

Assumes one engineer, part-to-full time. Durations are honest estimates including the debugging swamps; calendar time also includes Phase 4's mandatory data-accumulation window.

| Week | Milestone | Exit gate |
|---|---|---|
| 1 | **M0:** Phase 0 complete | Diff tool classifies all 10 fixture regressions correctly |
| 2–4 | **M1:** Phase 1 MVP | All 10 regressions caught; audit loop running; retro written |
| 5–9 | **M2:** Phase 2 symbol-level | 15/15 regressions; false-selection halved; retro written |
| 10–13 | **M3:** Phase 3 noise & flakiness | Stability report; flaky quarantine live; risk bound computed |
| 13–24 | *(data accumulates; run the system daily; harden)* | ≥ 100 commits of history; ≥ 200 audits |
| 24–34 | **M4:** Phase 4 ML | Replay curve published; 4-week shadow clean; promote or document why-not |
| 34–40 | **M5:** Phase 5 scale (only if needed) | p95 < 500 ms at 10⁶ rows |

**The single most important scheduling rule:** M1–M3 each end with a *retro document*. If a retro reveals the previous phase's numbers are bad (high miss rate, recorder too slow), you fix that phase — you do not stack the next phase on a cracked foundation. Phases are gates, not suggestions.

---

# 14. Risks and Mitigations

| # | Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|---|
| R1 | Recorder overhead makes recording unacceptable | Medium | High | Option A contexts first; measure at M1; fall back to sharded recording (record 1/N of tests per main run, rotate) |
| R2 | pytest-xdist context merging bugs → silent trace corruption | High | Critical | Integration test with `-n 4` from day one; determinism test; per-worker files handled explicitly |
| R3 | Path normalization mismatches → mass false skips | Medium | Critical | Property tests (Step 0.3); canary system catches residue |
| R4 | Fixture project unrepresentative → false confidence | Medium | High | Second real-project testbed at M1; grow planted regressions from real post-mortems |
| R5 | ML phase finds nothing (deterministic already optimal at your scale) | Medium | Low | Reframe as finding; replay harness + dataset remain valuable; document |
| R6 | Data-accumulation wall-clock stalls momentum | High | Medium | Plan M1–M3 hardening/ports during the window; the system is in daily use and generating value meanwhile |
| R7 | Scope creep toward "general CI platform" | High | Medium | Non-goals (3.2) reviewed at every milestone |
| R8 | One giant refactor in host project invalidates all traces | Certain (eventually) | Medium | Env fingerprint + snapshot staleness fallback already handle it: full run, re-record, move on |
| R9 | Flaky tests erode trust in the tool ("the selector is broken" when it's the tests) | High | Medium | Quarantine UX, weekly flaky report, blame attribution in explanations ("this test is quarantined-flaky") |

---

# 15. Reading List

Ordered by when you'll need them:

**Before Phase 1:**
- `coverage.py` docs — the "dynamic contexts" section specifically
- pytest plugin authoring guide (hooks: `pytest_runtest_setup/teardown`, `pytest_sessionfinish`)

**Before Phase 2:**
- **Ekstazi** — Gligoric et al., *"Practical Regression Test Selection with Dynamic File Dependencies"* (ISSTA 2015). The reference for making dynamic dependency tracking cheap enough to be practical.
- **STARTS** — Böhme & Ramanathan, *"STARTS: STAtic Runtime Test Selection"* — the static+dynamic hybrid rationale.
- **HyRTS** — Zhang, *"Hybrid Regression Test Selection"* (ICSE 2018) — when to be fine-grained vs. coarse.

**Before Phase 3:**
- **DeFlaker** — Bell et al., *"DeFlaker: Automatically Detecting Flaky Tests"* (ICSE 2018) — the "no code change ⇒ status flip = flaky" heuristic we adapt with symbol precision.
- Luo et al., *"An Empirical Analysis of Flaky Tests"* (FSE 2014) — taxonomy of flakiness causes.
- Clopper–Pearson interval — any statistics reference; you'll implement it in 20 lines.

**Before Phase 4:**
- **Machalica et al.**, *"Predictive Test Selection"* (Facebook/Meta, FSE 2019) — the blueprint for this entire phase; read it twice.
- Google's TSE work on test selection at scale and flaky test mitigation (search: *"Google flaky tests"* — the Google Testing Blog posts plus the associated TSE papers).
- Any gradient boosting practical guide (LightGBM docs suffice) + "calibration" chapter of any ML textbook (reliability diagrams, Platt scaling).
- Bandit/exploration literature — skim only; the takeaway ("you must keep exploring or your data rots") is what matters.

**Before Phase 5:**
- Postgres partitioning docs; your query planner's `EXPLAIN ANALYZE` output will teach you the rest.

---

# 16. Appendices

## Appendix A — CLI surface (target state)

```
tbs record [--suite CMD] [--shards N]        # run suite w/ per-test coverage, store traces
tbs select [BASE..HEAD] [--explain|--json]   # print selected tests
tbs run    [BASE..HEAD] [--record-if-main]   # select + pytest + store outcomes
tbs audit  [--rate 0.1]                      # full run + counterfactual comparison
tbs stats  [--risk|--flaky|--volatility]     # dashboards
tbs replay --from DATE --to DATE [--tau X]   # historical evaluation
tbs train  [--as-of DATE]                    # Phase 4: fit + calibrate model
tbs diff   BASE..HEAD [--json]               # debug: classified changed regions
```

## Appendix B — Trace record, versioned schema evolution

- **v1 (Phase 1):** line sets per test per file + outcome + duration + env fingerprint.
- **v2 (Phase 2):** adds `symbols` per file, `file_deps` (I/O reads), `symbol_table_hash` per file (detects when a stored trace's symbol mapping is stale vs. current AST).
- **v3 (Phase 3):** adds per-run trace instances (for volatility), `flakiness_score` snapshot.
- **v4 (Phase 4):** adds `feature_vector` cache per (commit, test) pair for replay speed.
- Migration rule: readers must handle all versions ≥ their phase; writers write only the latest. Old traces are never rewritten — re-record instead.

## Appendix C — The 15 planted regression commits (fixture spec)

| # | Type | Change | Expected selection |
|---|---|---|---|
| 1–3 | Direct logic break | Alter discount/tax/auth logic | Exactly the covering tests |
| 4–5 | Distant dependency | Change constant asserted by a far-away test | Covering tests incl. the distant one |
| 6–7 | Config change | Edit YAML settings / .env.example | Dependent tests (P2+) / all (P1) |
| 8–9 | Delete/rename | Remove a helper; rename a public function | Covering tests + importer closure |
| 10 | Wide utility change | Touch shared `db.py` helper | ~All tests (tests over-selection safety) |
| 11–15 | Symbol-level discrimination (added in P2) | Change one function in a 5-symbol module | Only that symbol's covering tests |
| +2 | Planted flaky tests (added in P3) | `random`/`time` dependent assertions | Detector must quarantine both |

## Appendix D — Glossary

- **Trace:** recorded set of code regions (files/lines/symbols) executed by one test in one run.
- **Selection:** the set of tests chosen to run for a given change.
- **False skip:** a test that would have failed but was not selected. The catastrophic error.
- **False selection:** a selected test that could not have been affected. The wasteful error.
- **Snapshot:** a full-suite trace recording at a specific commit.
- **Canary:** an unselected test run anyway, for monitoring and exploration.
- **Audit:** a full-suite run used to measure what selection would have missed.
- **Replay:** counterfactual evaluation of a selection policy over recorded history.
- **Shadow mode:** model predicts and logs but does not decide.
- **Env fingerprint:** hash of interpreter version + dependency lockfile.
- **Quarantine:** flaky-test designation: always selected if relevant, retried on failure, never trusted as a regression signal without corroboration.
- **τ (tau):** the failure-probability threshold; the risk-budget dial.

---

*End of plan. The plan is a living document: every phase retro (Steps 1.7, 2.6, 3.6, 4.8) should end with a diff to this file. A plan that survives contact with reality unchanged was not ambitious enough.*
