"""Run a test suite under per-test coverage and produce a trace record."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from tbs.diff.symbols import line_to_symbol

SCHEMA_VERSION = 2


@dataclass
class TestTrace:
    __test__ = False  # not a pytest test class (name prefix only)

    test_id: str  # pytest nodeid (repo-relative)
    outcome: str  # passed | failed | error | skipped
    duration_ms: int
    coverage: dict[str, list[int]] = field(default_factory=dict)  # file -> sorted lines
    symbols: dict[str, list[str]] = field(default_factory=dict)  # file -> symbol qualnames (v2)
    file_deps: list[str] = field(default_factory=list)  # data/config files read (v2)


@dataclass
class TraceRecord:
    schema_version: int
    commit: str
    recorded_at: float
    env_fingerprint: str
    duration_ms_total: int
    tests: dict[str, TestTrace]
    run_id: str = ""  # 执行身份（幂等重试依据，TB 阶段）

    def to_json(self) -> str:
        return json.dumps(
            {
                "schema_version": self.schema_version,
                "commit": self.commit,
                "recorded_at": self.recorded_at,
                "env_fingerprint": self.env_fingerprint,
                "duration_ms_total": self.duration_ms_total,
                "run_id": self.run_id,
                "tests": {
                    t.test_id: {
                        "outcome": t.outcome,
                        "duration_ms": t.duration_ms,
                        "coverage": t.coverage,
                        "symbols": t.symbols,
                        "file_deps": t.file_deps,
                    }
                    for t in self.tests.values()
                },
            },
            indent=1,
        )

    @staticmethod
    def from_json(text: str) -> TraceRecord:
        d = json.loads(text)
        tests = {
            tid: TestTrace(
                test_id=tid,
                outcome=t["outcome"],
                duration_ms=t["duration_ms"],
                coverage=t["coverage"],
                symbols=t.get("symbols", {}),  # v1 records: absent
                file_deps=t.get("file_deps", []),  # v1 records: absent
            )
            for tid, t in d["tests"].items()
        }
        return TraceRecord(
            schema_version=d["schema_version"],
            commit=d["commit"],
            recorded_at=d["recorded_at"],
            env_fingerprint=d["env_fingerprint"],
            duration_ms_total=d["duration_ms_total"],
            tests=tests,
            run_id=d.get("run_id", ""),
        )


@dataclass
class RecordedRun:
    """One completed pytest execution and its reconciled trace record."""

    record: TraceRecord
    returncode: int


class PytestRunError(RuntimeError):
    """Pytest did not complete a recordable run; preserve its process status."""

    def __init__(self, returncode: int, stdout: str, stderr: str):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        super().__init__(
            f"pytest exited with code {returncode} (collection/usage "
            f"error); recording rejected. stderr: {stderr[-500:]}"
        )


_ENV_PROBE = r"""
import importlib.metadata
import json
import os
import platform

payload = {
    "implementation": platform.python_implementation(),
    "version": platform.python_version(),
    "build": platform.python_build(),
    "os": os.name,
    "system": platform.system(),
    "machine": platform.machine(),
    "distributions": sorted(
        (dist.metadata.get("Name") or "", dist.version)
        for dist in importlib.metadata.distributions()
    ),
}
print(json.dumps(payload, sort_keys=True))
"""


def env_fingerprint(repo: str, python: str | None = None) -> str:
    """Fingerprint the target interpreter, installed packages, and project locks."""
    try:
        proc = subprocess.run(
            [python or sys.executable, "-c", _ENV_PROBE],
            cwd=repo,
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise RuntimeError(f"environment probe failed to start: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"environment probe exited {proc.returncode}: {proc.stderr[-300:]}")
    try:
        payload = json.loads(proc.stdout)
        version = payload["version"]
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise RuntimeError("environment probe returned invalid metadata") from exc

    h = hashlib.sha256()
    h.update(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
    for name in ("requirements.txt", "poetry.lock", "uv.lock", "Pipfile.lock", "pyproject.toml"):
        p = Path(repo) / name
        if p.exists():
            h.update(p.read_bytes())
    return f"py{version}+{h.hexdigest()[:12]}"


def head_commit(repo: str) -> str:
    out = subprocess.run(
        ["git", "-C", repo, "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


def _load_report(report_file: Path) -> dict[str, TestTrace]:
    """Load and merge per-worker/chunk report files written by the plugin.
    (流式分块 + xdist：run 目录下所有 JSON 都是报告的组成部分。)"""
    data: dict = {}
    run_dir = Path(os.environ.get("TBS_RUN_DIR", report_file.parent))
    for part in sorted(run_dir.glob("*.json")):
        for nid, entry in json.loads(part.read_text()).items():
            if nid not in data:
                data[nid] = entry
                continue
            # 评审 P1.1：重复 nodeid 做字段级合并，绝不最后写入覆盖——
            # 稀疏后条目不得替换完整轨迹
            cur = data[nid]
            for key in ("coverage", "symbols", "file_deps"):
                if not cur.get(key) and entry.get(key):
                    cur[key] = entry[key]
            cur["duration_s"] = max(cur.get("duration_s", 0.0), entry.get("duration_s", 0.0))
            if entry.get("outcome") in ("failed", "error"):
                cur["outcome"] = entry["outcome"]
    return {
        nid: TestTrace(
            test_id=nid,
            outcome=e["outcome"],
            duration_ms=int(e.get("duration_s", 0.0) * 1000),
            coverage=e.get("coverage", {}),
            file_deps=e.get("file_deps", []),
        )
        for nid, e in data.items()
    }


def _attach_symbols(tests: dict[str, TestTrace], repo: str) -> None:
    """Map covered lines to enclosing symbols (line->symbol is a pure function
    of the source at the recorded commit, so this adds zero runtime cost)."""
    line_maps: dict[str, dict[int, str]] = {}
    for trace in tests.values():
        for fpath, lines in trace.coverage.items():
            if not fpath.endswith(".py"):
                continue
            if fpath not in line_maps:
                src_path = Path(repo) / fpath
                line_maps[fpath] = line_to_symbol(src_path.read_text()) if src_path.exists() else {}
            lmap = line_maps[fpath]
            trace.symbols[fpath] = sorted({lmap.get(line, "<module>") for line in lines})


def collect_test_ids(
    repo: str, python: str | None = None, paths: list[str] | None = None
) -> list[str]:
    """Enumerate test nodeids without running them, optionally for target paths."""
    repo = str(Path(repo).resolve())
    cmd = [
        python or sys.executable,
        "-m",
        "pytest",
        "--collect-only",
        "-q",
        "-p",
        "no:cacheprovider",
        f"--rootdir={repo}",
    ]
    if paths:
        cmd.extend(paths)
    out = subprocess.run(
        cmd,
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        raise RuntimeError(f"pytest collection failed: {out.stderr[-300:]}")
    return [
        line.strip()
        for line in out.stdout.splitlines()
        if "::" in line and not line.startswith((" ", "<", "="))
    ]


def iter_chunk_records(run_dir: Path):
    """逐条产出 (nodeid, entry)——流式摄入的读取端（不构造完整记录）。"""
    for part in sorted(Path(run_dir).glob("*.json")):
        yield from json.loads(part.read_text()).items()


def run_and_stream(
    repo: str, store, python: str | None = None, pytest_args: list[str] | None = None
) -> tuple[str, int]:
    """P2.1：跑套件产生分块，逐块摄入；不构造完整 TraceRecord。"""
    repo = str(Path(repo).resolve())
    import uuid

    run_id = uuid.uuid4().hex[:12]
    run_dir = Path(repo) / ".tbs" / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["TBS_REPO"] = repo
    env["TBS_RUN_DIR"] = str(run_dir)
    env["TBS_REPORT_FILE"] = str(run_dir / "recording.report.json")
    cmd = [
        python or sys.executable,
        "-m",
        "pytest",
        "-p",
        "tbs.recorder.pytest_plugin",
        "-p",
        "no:cacheprovider",
        f"--rootdir={repo}",
        "--tb=no",
        "-q",
        *(pytest_args or []),
    ]
    proc = subprocess.run(cmd, cwd=repo, env=env, check=False, capture_output=True, text=True)
    if proc.returncode not in (0, 1):
        raise RuntimeError(f"pytest exited {proc.returncode}: {proc.stderr[-300:]}")
    collected = set(collect_test_ids(repo, python=python))
    received = {nid for nid, _ in iter_chunk_records(run_dir)}
    if collected != received:
        missing = sorted(collected - received)
        unexpected = sorted(received - collected)
        raise RuntimeError(
            "incomplete stream: collected/received mismatch "
            f"({len(missing)} missing, {len(unexpected)} unexpected; "
            f"missing examples: {missing[:3]}, unexpected examples: {unexpected[:3]}); "
            "snapshot rejected"
        )
    n = store.ingest_stream(
        head_commit(repo),
        env_fingerprint(repo, python=python),
        run_id,
        _attach_symbols_stream(iter_chunk_records(run_dir), repo),
    )
    return head_commit(repo), n


def _attach_symbols_stream(records, repo: str):
    """逐条为流式记录附加符号（行->符号映射按文件缓存，内存有界）。"""
    line_maps: dict[str, dict[int, str]] = {}
    for nid, entry in records:
        syms: dict[str, list[str]] = {}
        for fpath, lines in entry.get("coverage", {}).items():
            if not fpath.endswith(".py"):
                continue
            if fpath not in line_maps:
                p = Path(repo) / fpath
                line_maps[fpath] = line_to_symbol(p.read_text()) if p.exists() else {}
            lmap = line_maps[fpath]
            syms[fpath] = sorted({lmap.get(line, "<module>") for line in lines})
        entry["symbols"] = syms
        yield nid, entry


def run_and_record(
    repo: str,
    pytest_args: list[str] | None = None,
    python: str | None = None,
    expected_test_ids: Iterable[str] | None = None,
) -> TraceRecord:
    """Run tests under per-test coverage and return the reconciled record."""
    return run_and_record_result(repo, pytest_args, python, expected_test_ids).record


def run_and_record_result(
    repo: str,
    pytest_args: list[str] | None = None,
    python: str | None = None,
    expected_test_ids: Iterable[str] | None = None,
    echo: bool = False,
) -> RecordedRun:
    """Run once, preserve pytest's status, and reconcile an explicit universe.

    Full recording and auditing leave ``expected_test_ids`` unset, which always
    means the complete collection. Delta, shard, and selected-run callers must
    pass their selected IDs explicitly; pytest argument shapes are never used
    to infer scope. ``echo`` forwards captured output for execution-facing CLIs.
    """
    repo = str(Path(repo).resolve())
    # 唯一 run 目录（评审 Phase 0）：每次录制独立 run_id，xdist worker
    # 只写自己的 part 文件，重试/并发不互相覆盖。
    import uuid

    run_id = uuid.uuid4().hex[:12]
    run_dir = Path(repo) / ".tbs" / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    report_file = run_dir / "recording.report.json"

    env = dict(os.environ)
    env["TBS_REPO"] = repo
    env["TBS_REPORT_FILE"] = str(report_file)
    env["TBS_RUN_DIR"] = str(run_dir)

    cmd = [
        python or sys.executable,
        "-m",
        "pytest",
        "-p",
        "tbs.recorder.pytest_plugin",
        "-p",
        "no:cacheprovider",
        f"--rootdir={repo}",  # keep nodeids relative to the target repo
        "--tb=no",
        "-q",
        *(pytest_args or []),
    ]
    start = time.monotonic()
    proc = subprocess.run(cmd, cwd=repo, env=env, check=False, capture_output=True, text=True)
    duration_ms = int((time.monotonic() - start) * 1000)
    # 评审：pytest 返回码必须检查。0=全过，1=有测试失败（合法）；
    # 2/3/4=收集错误/用法错误/中断——此时产出的是不完整数据，拒绝。
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    if echo:
        sys.stdout.write(stdout)
        sys.stderr.write(stderr)
    if proc.returncode not in (0, 1):
        raise PytestRunError(proc.returncode, stdout, stderr)

    tests = _load_report(report_file)

    # Reconcile against caller intent, never against the spelling of pytest args.
    # Thus xdist still reconciles the full collection, while -k, nodeid/path
    # filters, and early-stop options cannot silently publish a partial full run.
    expected = (
        set(expected_test_ids)
        if expected_test_ids is not None
        else set(collect_test_ids(repo, python=python))
    )
    received = set(tests)
    if expected != received:
        missing = sorted(expected - received)
        unexpected = sorted(received - expected)
        raise RuntimeError(
            "incomplete recording: expected test universe does not match traces "
            f"({len(missing)} missing, {len(unexpected)} unexpected; "
            f"missing examples: {missing[:3]}, unexpected examples: {unexpected[:3]}); "
            "snapshot rejected"
        )

    _attach_symbols(tests, repo)

    record = TraceRecord(
        schema_version=SCHEMA_VERSION,
        commit=head_commit(repo),
        recorded_at=time.time(),
        env_fingerprint=env_fingerprint(repo, python=python),
        duration_ms_total=duration_ms,
        tests=tests,
        run_id=run_id,
    )
    return RecordedRun(record=record, returncode=proc.returncode)
