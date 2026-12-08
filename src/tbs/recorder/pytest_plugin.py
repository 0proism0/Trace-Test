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

# 流式分块（TB 阶段）：结果按块落盘，内存由块大小有界，而不是整会话累积
_chunk_seq = 0
_CHUNK_SIZE = int(os.environ.get("TBS_CHUNK_SIZE", "200"))


_flushed_ids: set[str] = set()  # 已落盘的测试（防止 teardown 期 logreport 复活）


_buffer_bytes = 0
_CHUNK_BYTES = int(os.environ.get("TBS_CHUNK_BYTES", str(8 * 1024 * 1024)))


def _flush_chunk() -> None:
    """将当前缓冲写为一个 chunk 文件并清空。字节有界 + 临时文件原子改名。"""
    global _chunk_seq, _buffer_bytes
    run_dir = os.environ.get("TBS_RUN_DIR")
    if not run_dir or not _results:
        return
    Path(run_dir).mkdir(parents=True, exist_ok=True)
    _chunk_seq += 1
    final = Path(run_dir) / f"chunk-{os.getpid()}-{_chunk_seq:05d}.json"
    tmp = final.with_suffix(".tmp")
    with open(tmp, "w") as f:  # 临时文件 + 原子改名：读者永远看不到半文件
        json.dump(_results, f)
    os.replace(tmp, final)
    _flushed_ids.update(_results.keys())
    _results.clear()
    _buffer_bytes = 0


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
    global _tracking, _buffer_bytes
    if _cov is not None:
        _cov.stop()
        cov_map: dict[str, list[int]] = {}
        data = _cov.get_data()
        for fname in data.measured_files():
            rel = os.path.relpath(fname, _repo)
            if rel.startswith(".."):  # interpreter / site-packages: skip
                continue
            lines = data.lines(fname) or []
            cov_map[rel.replace(os.sep, "/")] = sorted(lines)
        entry = _results.setdefault(item.nodeid, {"outcome": "passed", "duration_s": 0.0})
        entry["coverage"] = cov_map
        entry["file_deps"] = sorted(_read_files)
        # 字节有界估计（在条目完整后累计）
        _buffer_bytes += len(json.dumps(entry))
    _tracking = False
    # 不在此处冲刷：teardown 阶段的 logreport 还没到，条目未最终定型


@pytest.hookimpl
def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    """Record outcome + duration for each test phase (setup/call/teardown)."""
    if report.nodeid in _flushed_ids:
        return  # 该测试已落盘；teardown 阶段的 logreport 不得复活空条目
    entry = _results.setdefault(report.nodeid, {"outcome": "passed", "duration_s": 0.0})
    entry["duration_s"] += report.duration
    if report.failed:
        entry["outcome"] = "failed" if report.when == "call" else "error"
    elif report.skipped and report.when == "setup":
        entry["outcome"] = "skipped"
    # 评审 P1.1：只有该测试的最终 teardown 报告合并后才允许冲刷；
    # 冲刷条件 = 测试数阈值或序列化字节阈值
    if report.when == "teardown" and (
        len(_results) >= _CHUNK_SIZE or _buffer_bytes >= _CHUNK_BYTES
    ):
        _flush_chunk()


def pytest_sessionfinish(session: pytest.Session) -> None:
    _flush_chunk()  # 收尾冲刷剩余缓冲（chunk 文件由 runner 合并）
