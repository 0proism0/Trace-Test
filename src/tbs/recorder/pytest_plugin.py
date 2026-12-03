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
    global _repo
    _repo = os.environ.get("TBS_REPO") or str(config.rootdir)
    builtins.open = _tracking_open(_orig_builtins_open)
    io.open = _tracking_open(_orig_io_open)


def pytest_unconfigure(config: pytest.Config) -> None:
    builtins.open = _orig_builtins_open
    io.open = _orig_io_open


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    global _cov, _tracking
    _read_files.clear()
    # source= restricts tracing to the repo: site-packages lines are never
    # selected on (they're filtered out anyway), and tracing them per-test
    # was measured at ~7x overhead on a real project vs ~1.2x with source=.
    _cov = coverage.Coverage(data_file=None, config_file=False, branch=False,
                             source=[_repo])
    _cov.start()
    _tracking = True


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item: pytest.Item) -> None:
    global _cov
    if _cov is None:
        return
    _cov.stop()
    cov_map: dict[str, list[int]] = {}
    data = _cov.get_data()
    for fname in data.measured_files():
        rel = os.path.relpath(fname, _repo)
        if rel.startswith(".."):    # interpreter / site-packages: skip
            continue
        lines = data.lines(fname) or []
        cov_map[rel.replace(os.sep, "/")] = sorted(lines)
    global _tracking
    _tracking = False
    entry = _results.setdefault(item.nodeid, {"outcome": "passed", "duration_s": 0.0})
    entry["coverage"] = cov_map
    entry["file_deps"] = sorted(_read_files)
    _cov = None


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
        Path(report_file).parent.mkdir(parents=True, exist_ok=True)
        with open(report_file, "w") as f:
            json.dump(_results, f)
