"""pytest plugin: capture per-test coverage.

Loaded by `tbs record` via `-p tbs.recorder.pytest_plugin`.

Strategy: a fresh coverage.Coverage collector per test (start in setup,
stop+harvest in teardown). We deliberately avoid coverage's "dynamic
contexts" because dynamic_context=test_function auto-switches contexts
when it sees a function named test_* run, overriding manual switching.

Outputs two files (paths via env vars):
  TBS_REPORT_FILE: JSON {nodeid: {outcome, duration_s, coverage: {relpath: [lines]}}}
"""

from __future__ import annotations

import builtins
import io
import json
import os
from pathlib import Path

import coverage
import pytest

_cov: coverage.Coverage | None = None
_results: dict[str, dict] = {}
_repo: str = ""

# --- file-read tracking (config/data dependency capture) ---
_read_files: set[str] = set()
_tracking = False
_orig_builtins_open = builtins.open
_orig_io_open = io.open


def _record_read(file) -> None:
    try:
        path = os.path.abspath(os.fspath(file))
    except TypeError:
        return  # fd int or non-path
    rel = os.path.relpath(path, _repo)
    if not rel.startswith(".."):
        _read_files.add(rel.replace(os.sep, "/"))


def _tracking_open(orig):
    def wrapper(file, mode="r", *args, **kwargs):
        f = orig(file, mode, *args, **kwargs)
        if _tracking and "r" in mode and not any(m in mode for m in "wax+"):
            _record_read(file)
        return f

    return wrapper


def pytest_configure(config: pytest.Config) -> None:
    global _repo, _cov
    # pytest 9 renamed Config.rootdir -> rootpath; support both
    root = getattr(config, "rootpath", None) or getattr(config, "rootdir", ".")
    _repo = os.environ.get("TBS_REPO") or str(root)
    # ONE collector per worker, reused across tests. Measured on Flask
    # (490 tests): per-test Coverage() construction cost ~7s of ~9s total
    # overhead; tracing itself costs <1s. source= limits tracing to the repo.
    _cov = coverage.Coverage(data_file=None, config_file=False, branch=False, source=[_repo])
    builtins.open = _tracking_open(_orig_builtins_open)
    io.open = _tracking_open(_orig_io_open)


def pytest_unconfigure(config: pytest.Config) -> None:
    builtins.open = _orig_builtins_open
    io.open = _orig_io_open


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    global _tracking
    _read_files.clear()
    if _cov is not None:
        _cov.erase()  # clear previous test's data, keep the collector
        _cov.start()
    _tracking = True


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item: pytest.Item) -> None:
    if _cov is None:
        return
    _cov.stop()
    cov_map: dict[str, list[int]] = {}
    data = _cov.get_data()
    for fname in data.measured_files():
        rel = os.path.relpath(fname, _repo)
        if rel.startswith(".."):  # interpreter / site-packages: skip
            continue
        lines = data.lines(fname) or []
        cov_map[rel.replace(os.sep, "/")] = sorted(lines)
    global _tracking
    _tracking = False
    entry = _results.setdefault(item.nodeid, {"outcome": "passed", "duration_s": 0.0})
    entry["coverage"] = cov_map
    entry["file_deps"] = sorted(_read_files)
    # NOTE: _cov stays alive — the collector is shared across tests


@pytest.hookimpl
def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Record outcome + duration for each test phase (setup/call/teardown)."""
    entry = _results.setdefault(report.nodeid, {"outcome": "passed", "duration_s": 0.0})
    entry["duration_s"] += report.duration
    if report.failed:
        entry["outcome"] = "failed" if report.when == "call" else "error"
    elif report.skipped and report.when == "setup":
        entry["outcome"] = "skipped"


def pytest_sessionfinish(session: pytest.Session) -> None:
    report_file = os.environ.get("TBS_REPORT_FILE")
    if report_file:
        # pytest-xdist: every worker writes its OWN part file (per-pid);
        # the runner merges them. A single shared file would lose tests.
        part_file = f"{report_file}.{os.getpid()}"
        Path(part_file).parent.mkdir(parents=True, exist_ok=True)
        with open(part_file, "w") as f:
            json.dump(_results, f)
