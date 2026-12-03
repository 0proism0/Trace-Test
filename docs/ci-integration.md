# CI Integration (GitHub Actions recipe)

The three-job pattern from PLAN §1.5. `tbs` fails open: any doubt ⇒ full run.

## 1. Pull-request job — run only affected tests

```yaml
# .github/workflows/tbs-pr.yml
on: pull_request

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }        # need history for diffs + snapshot walk
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - run: pip install -e . && pip install -e your-project
      - name: Restore trace store
        uses: actions/cache@v4
        with:
          path: .tbs
          key: tbs-traces-${{ github.base_ref }}
          restore-keys: tbs-traces-
      - name: Run affected tests
        run: |
          if [ -d .tbs ] && tbs select "origin/${{ github.base_ref }}..HEAD" > /tmp/sel.txt; then
            if [ -s /tmp/sel.txt ]; then
              python -m pytest $(cat /tmp/sel.txt | tr '\n' ' ')
            else
              echo "no tests affected (plus canaries handled by tbs run)"
            fi
          else
            echo "no trace store yet -> full run"
            python -m pytest
          fi
```

(Simpler variant: just `tbs run "origin/base..HEAD"` — it falls back to a
full run automatically when there is no store or anything is stale.)

## 2. Post-merge job on main — refresh traces + outcomes

```yaml
# .github/workflows/tbs-main.yml
on:
  push: { branches: [main] }

jobs:
  record:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - run: pip install -e . && pip install -e your-project
      - name: Record traces (union-merged into the store)
        run: tbs record --repeat 2       # 2 runs: flaky detection data
      - name: Persist trace store
        uses: actions/cache/save@v4
        with:
          path: .tbs
          key: tbs-traces-main-${{ github.sha }}
```

## 3. Nightly job — the audit loop (never remove this)

```yaml
# .github/workflows/tbs-audit.yml
on:
  schedule: [{ cron: "0 3 * * *" }]

jobs:
  audit:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - run: pip install -e . && pip install -e your-project
      - name: Audit yesterday's merges
        run: |
          for sha in $(git rev-list --first-parent --since="24 hours ago" main); do
            tbs audit "$sha~1..$sha" || echo "::warning::false skip detected at $sha"
          done
          tbs stats --risk
      - name: Replay current policy over history
        run: tbs replay
```

## Operating rules (from PLAN §11–12)

- **Kill switch:** `TBS_DISABLE=1` / just run `pytest`. Document it in your
  team's runbook.
- **A confirmed false skip** ⇒ post-mortem + a new planted-regression case.
  Never merge a policy change with a known miss.
- **Watch `tbs stats --risk`**: the 95% upper bound only tightens with audit
  volume (~3,000 clean audits for a ≤ 0.1% claim). Budget the nightly job.
- **Canary rate** stays ≥ 3–5% forever: it is the exploration data that keeps
  traces and (future) ML honest.
