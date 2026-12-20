"""评测数据源快照化（Task 18，2026-12-20；TC-S16-33 配套）。

背景：replay 采集用 find_run_files 取该 session 全部 JSONL + turn:last 取
最新——而 logs/runs 的同名 session（test_session_billing_accum 等）每次
golden 跑 e2e 都会新增文件，评测基准随测试漂移（11-26 评 11-25 文件、
12-19 评 12-19 21:36 文件，两次数字对不上即此因）。

修复：EvalCase.run_file 指定后固定读 evals/snapshots/ 快照；未指定走
旧行为（向后兼容）。快照缺失必须清晰报错（防静默回退到漂移源）。
"""

from pathlib import Path

from app.eval.cases import EvalCase, load_case_file
from app.eval.runner import resolve_run_files

SNAP_DIR = Path(__file__).resolve().parents[2] / "evals" / "snapshots"
# smoke.yaml 实际引用的两个快照（测试守护它们不被误删）
BILLING_SNAP = "test_session_billing_accum_20261219_213612.jsonl"
FLASK_SNAP = "test_flask_session_20261219_202115.jsonl"


def test_resolve_returns_single_snapshot():
    """run_file 指定 → 只返回该快照（单文件，不再受 logs/runs 新增影响）。"""
    case = EvalCase(id="t1", session_id="test_session_billing_accum", run_file=BILLING_SNAP)
    files = resolve_run_files(case, "test_session_billing_accum")
    assert len(files) == 1
    assert files[0] == SNAP_DIR / BILLING_SNAP
    assert files[0].exists(), "快照文件必须真实存在（删了要补，不许静默回退）"


def test_resolve_missing_snapshot_raises():
    """快照缺失 → FileNotFoundError 含 case id 与路径（防静默漂移回退）。"""
    case = EvalCase(id="EV-X", session_id="s", run_file="no_such_snapshot.jsonl")
    try:
        resolve_run_files(case, "s")
        raise AssertionError("缺失快照未报错——会静默回退到漂移源")
    except FileNotFoundError as e:
        assert "EV-X" in str(e) and "no_such_snapshot.jsonl" in str(e)


def test_resolve_without_run_file_uses_find_run_files(monkeypatch):
    """未指定 run_file → 走旧行为 find_run_files（向后兼容）。"""
    called = {}

    def fake_find(sid, **kw):
        called["sid"] = sid
        return [Path("/tmp/legacy.jsonl")]

    import app.eval.runner as runner_mod
    monkeypatch.setattr(runner_mod.trace_collector, "find_run_files", fake_find)
    case = EvalCase(id="t2", session_id="legacy_session")
    files = resolve_run_files(case, "legacy_session")
    assert called["sid"] == "legacy_session"
    assert files == [Path("/tmp/legacy.jsonl")]


def test_smoke_yaml_cases_carry_run_file():
    """smoke.yaml 两个有 JSONL 的 replay case 已固定快照（防回归回漂移）。"""
    cf = load_case_file(Path(__file__).resolve().parents[2] / "evals" / "cases" / "smoke.yaml")
    by_id = {c.id: c for c in cf.cases}
    assert by_id["EV-REPLAY-001"].run_file == BILLING_SNAP
    assert by_id["EV-REPLAY-003"].run_file == FLASK_SNAP
    # EV-REPLAY-002 仅 DB（JSONL 已清理），不指定快照走 incomplete_data 路径
    assert by_id["EV-REPLAY-002"].run_file is None
