"""compute_metrics / 指纹 / wall_time / 时间线 —— 纯函数单测（fixture，不依赖真库）。"""

from __future__ import annotations

from datetime import datetime, timedelta

from app.eval.metrics import (
    action_fingerprint,
    build_timeline,
    compute_dup_metrics,
    compute_metrics,
)


def _node(
    node_type: str,
    *,
    action: str | None = None,
    params: dict | None = None,
    result: dict | None = None,
    success: bool = True,
    iteration: int = 0,
    is_final: bool = False,
    meta: dict | None = None,
    created_at: datetime | None = None,
) -> dict:
    n = {
        "node_type": node_type,
        "action": action,
        "params": params,
        "result": result,
        "success": success,
        "iteration": iteration,
        "is_final": is_final,
        "meta_data": meta or {},
        "content": "x",
    }
    if created_at is not None:
        n["created_at"] = created_at
    return n


class TestActionFingerprint:
    def test_same_params_same_fingerprint(self):
        a = action_fingerprint("write", {"path": "a.txt", "n": 1})
        b = action_fingerprint("write", {"n": 1, "path": "a.txt"})  # 键序无关
        assert a == b

    def test_diff_params_diff_fingerprint(self):
        assert action_fingerprint("write", {"path": "a"}) != action_fingerprint(
            "write", {"path": "b"}
        )

    def test_action_matters(self):
        assert action_fingerprint("write", {}) != action_fingerprint("read", {})


class TestComputeDupMetrics:
    def test_no_actions(self):
        dup, consec, rrep = compute_dup_metrics([_node("thought")])
        assert dup is None and consec is None and rrep is None

    def test_all_unique(self):
        nodes = [
            _node("next_moves", action="a", params={"i": i}) for i in range(3)
        ]
        dup, consec, _ = compute_dup_metrics(nodes)
        assert dup == 0.0
        assert consec == 1

    def test_repeat_and_consecutive(self):
        # a a a b → dup_extra=2/4=0.5, max_run=3
        nodes = [
            _node("next_moves", action="a", params={"p": 1}),
            _node("next_moves", action="a", params={"p": 1}),
            _node("next_moves", action="a", params={"p": 1}),
            _node("next_moves", action="b", params={"p": 2}),
        ]
        dup, consec, _ = compute_dup_metrics(nodes)
        assert dup == 0.5
        assert consec == 3

    def test_result_repeat(self):
        nodes = [
            _node("observation", result={"ok": True}),
            _node("observation", result={"ok": True}),
            _node("observation", result={"ok": True}),
            _node("observation", result={"ok": False}),
        ]
        _, _, rrep = compute_dup_metrics(nodes)
        # max_rep=3 → (3-1)/4 = 0.5
        assert rrep == 0.5


class TestComputeMetrics:
    def test_jsonl_aggregation(self):
        events = [
            {"event": "llm_call", "prompt_tokens": 100, "completion_tokens": 20,
             "cost": 0.001, "latency_ms": 1000},
            {"event": "llm_call", "prompt_tokens": 200, "completion_tokens": 30,
             "cost": 0.002, "latency_ms": 2000},
            {"event": "tool_call", "tool": "t", "ok": True, "duration_ms": 10},
            {"event": "tool_call", "tool": "t", "ok": False, "duration_ms": 20,
             "error_code": "E1"},
            {"event": "guard_deny", "tool": "t", "error_code": "DENY"},
        ]
        m = compute_metrics(events=events)
        assert m.llm_calls == 2
        assert m.prompt_tokens == 300
        assert m.completion_tokens == 50
        assert abs(m.cost - 0.003) < 1e-9
        assert m.tool_calls == 2
        assert m.tool_fails == 1
        assert m.tool_failure_rate == 0.5
        assert m.tool_denies == 1
        assert abs(m.guard_deny_rate - 1 / 3) < 1e-3
        assert m.tool_duration_ms_max == 20
        assert m.has_jsonl is True

    def test_empty_jsonl_all_none(self):
        m = compute_metrics(events=[])
        assert m.llm_calls is None
        assert m.tool_calls is None
        assert m.has_jsonl is False

    def test_db_steps(self):
        nodes = [
            _node("thought", iteration=0),
            _node("planning", iteration=0),
            _node("next_moves", action="x", params={"a": 1}, iteration=1),
            _node("observation", iteration=1),
            _node("next_moves", action="x", params={"a": 1}, iteration=1,
                  is_final=True),
        ]
        m = compute_metrics(nodes=nodes)
        assert m.step_total == 5
        assert m.step_actions == 2
        assert m.iterations == 2  # max(1)+1
        assert m.has_db is True
        assert m.task_status == "completed"  # is_final 兜底

    def test_task_status_and_wall_time_from_task(self):
        task = {"status": "completed", "execution_time": 42.5}
        m = compute_metrics(nodes=[_node("thought")], task=task)
        assert m.task_status == "completed"
        assert m.wall_time_s == 42.5

    def test_wall_time_from_jsonl_turn_spans(self):
        # 两段：段内 10s + 段内 5s，中间空档 200s（>120）→ 15s
        t0 = 1000.0
        events = [
            {"event": "llm_call", "ts": t0, "prompt_tokens": 1, "completion_tokens": 1},
            {"event": "llm_call", "ts": t0 + 10, "prompt_tokens": 1, "completion_tokens": 1},
            {"event": "llm_call", "ts": t0 + 310, "prompt_tokens": 1, "completion_tokens": 1},
            {"event": "llm_call", "ts": t0 + 315, "prompt_tokens": 1, "completion_tokens": 1},
        ]
        m = compute_metrics(events=events)
        assert m.wall_time_s == 15.0

    def test_wall_time_none_when_no_source(self):
        m = compute_metrics(nodes=[_node("thought")], task=None, events=[])
        assert m.wall_time_s is None

    def test_cost_fallback_from_ctx_usage(self):
        m = compute_metrics(events=[], ctx_usage={"billed_cost": 0.123})
        assert m.cost == 0.123

    def test_journal_anomalies(self):
        journal = [
            {"status": "done"},
            {"status": "failed"},
            {"status": "ambiguous"},
            {"status": "running"},
        ]
        m = compute_metrics(nodes=[_node("thought")], journal=journal)
        assert m.journal_anomalies == 3

    def test_parse_errors_passthrough(self):
        m = compute_metrics(events=[])
        assert m.parse_errors == 0


class TestTimeline:
    def test_short_timeline(self):
        nodes = [_node("thought"), _node("next_moves", action="a", success=True,
                                          meta={"duration_ms": 12})]
        tl = build_timeline(nodes)
        assert len(tl) == 2
        assert "[1] thought" in tl[0]
        assert "a ok 12ms" in tl[1]

    def test_long_timeline_omits_middle(self):
        nodes = [_node("thought") for _ in range(50)]
        tl = build_timeline(nodes, limit=10)
        assert any("省略" in line for line in tl)
        assert len(tl) <= 12
