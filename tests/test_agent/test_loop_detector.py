"""LoopDetector 三类死循环检测单测 + main_graph 接线契约（A1，TC-S16-25）。

背景：LoopDetector 此前零调用点（A1），且振荡分支条件是死代码——
ABAB 历史经 _find_plan_index 产生 pattern=[0,1,0,1]，外层条件
`pattern[1] == pattern[2]`（1==0）永不成立。本文件固化三类语义，
并以源码契约断言 _execute_todo_with_loop 已接入 detect/record/收尾。
"""
from app.agent.state import (
    ExecutionContext,
    LoopDetectionResult,
    LoopDetector,
)


def _plan(action: str, **params) -> list[dict]:
    return [{"action": action, "params": params}]


def test_exact_loop_terminates_at_third_occurrence():
    """同一计划（action+params 全同）出现 3 次 → INFINITE_LOOP。"""
    det = LoopDetector()
    ctx = ExecutionContext()
    p = _plan("search", query="python")
    ctx.record_plan(p)
    ctx.record_plan(p)
    obs = det.detect(ctx, p)
    assert obs.should_terminate is True
    assert obs.loop_status == LoopDetectionResult.INFINITE_LOOP
    assert obs.fallback_action == "return_last_result"
    assert obs.termination_reason and "死循环" in obs.termination_reason


def test_exact_loop_allows_two_occurrences():
    """只出现 2 次（当前为第 2 次）→ 正常放行。"""
    det = LoopDetector()
    ctx = ExecutionContext()
    p = _plan("search", query="python")
    ctx.record_plan(p)
    obs = det.detect(ctx, p)
    assert obs.should_terminate is False
    assert obs.loop_status == LoopDetectionResult.NORMAL


def test_exact_loop_params_must_match():
    """action 同但 params 不同 → 不算精确循环（correction 改参数放行）。"""
    det = LoopDetector()
    ctx = ExecutionContext()
    ctx.record_plan(_plan("search", query="a"))
    ctx.record_plan(_plan("search", query="a"))
    obs = det.detect(ctx, _plan("search", query="b"))
    assert obs.should_terminate is False


def test_oscillation_abab_terminates():
    """历史 [A,B,A,B]（阈值 4 满足）→ 振荡检测触发。"""
    det = LoopDetector()
    ctx = ExecutionContext()
    ctx.record_plan(_plan("read", path="a"))
    ctx.record_plan(_plan("write", path="b"))
    ctx.record_plan(_plan("read", path="a"))
    ctx.record_plan(_plan("write", path="b"))
    obs = det.detect(ctx, _plan("general_response", input="x"))
    assert obs.should_terminate is True, (
        "ABAB 历史应触发振荡检测：外层条件 pattern[1]==pattern[2] "
        "对 [0,1,0,1] 恒假，疑似死分支（A1 接线前取证）"
    )
    assert obs.loop_status == LoopDetectionResult.OSCILLATION
    assert obs.fallback_action == "merge_last_two_results"


def test_no_progress_terminates_on_identical_results():
    """连续 3 次结果完全相同 → NO_PROGRESS。"""
    det = LoopDetector()
    ctx = ExecutionContext()
    for _ in range(3):
        ctx.record_result({"data": {"files": ["x.py"], "count": 1}})
    obs = det.detect(ctx, _plan("general_response", input="x"))
    assert obs.should_terminate is True
    assert obs.loop_status == LoopDetectionResult.NO_PROGRESS
    assert obs.fallback_action == "summarize_partial_results"


def test_no_progress_different_results_pass():
    """结果不同 → 放行。"""
    det = LoopDetector()
    ctx = ExecutionContext()
    ctx.record_result({"data": {"count": 1}})
    ctx.record_result({"data": {"count": 2}})
    ctx.record_result({"data": {"count": 3}})
    obs = det.detect(ctx, _plan("general_response", input="x"))
    assert obs.should_terminate is False


# ===== A1 接线契约（源码级：_execute_todo_with_loop 必须接入） =====

def _loop_source() -> str:
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    return (root / "app/agent/graphs/main_graph.py").read_text(encoding="utf-8")


def test_wiring_detect_called_in_todo_loop():
    """待办主循环内调用 self._loop_detector.detect。"""
    src = _loop_source()
    assert "self._loop_detector.detect(" in src
    # 且在 _execute_todo_with_loop 函数体内（非仅 import/实例化）
    fn = src[src.index("async def _execute_todo_with_loop"):]
    fn = fn[:fn.index("async def _ensure_session_task_dir")]
    assert "self._loop_detector.detect(" in fn


def test_wiring_records_plan_and_result():
    """循环内 record_plan（检测后）与 record_result（无进展素材）。"""
    src = _loop_source()
    assert "context_obj.record_plan(" in src
    assert "context_obj.record_result(" in src
    # 历史按待办隔离，防止跨待办误判
    assert "context_obj.plan_history.clear()" in src


def test_wiring_loop_detector_exit_branch():
    """收尾区分 loop_detector 退出原因，不落进'最大循环次数'误导文案。"""
    src = _loop_source()
    assert 'exit_reason = "loop_detector"' in src
    assert 'exit_reason == "loop_detector"' in src
    # iteration 对 loop_detector 与 duplicate_call 同样按 loop_idx+1 计
    assert '"duplicate_call", "loop_detector"' in src
