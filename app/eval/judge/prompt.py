"""judge prompt 构建：trace 摘要（成本控制核心）+ rubric 指令。

预算：单次输入 ≤ ~6k tokens、输出 ≤ 800 tokens。
prompt 版本号进报告 meta，变更时 judge 缓存键随之失效。
"""

from __future__ import annotations

from typing import Any, Sequence

from app.eval.schemas import CaseResult, TaskMetrics

PROMPT_VERSION = "v1"

RUBRIC_DIMENSIONS = """\
- plan_quality: 计划合理性——planning 是否把任务分解为可执行步骤、覆盖关键环节
- step_efficiency: 步骤效率——有无空转/冗余往返（结合重复动作指标判断必要重试 vs 无效循环）
- tool_selection: 工具选择——action 是否与目标匹配、有无绕路或用错工具
- result_completeness: 结果完整性——最终回答/产出是否兑现任务要求
- error_recovery: 失败恢复——失败后是否引用错误信息调整策略（而不是原样重试）"""

OUTPUT_SCHEMA = """\
只输出一个 JSON 对象（不要 markdown 代码块、不要额外文字），schema：
{
  "scores": {"plan_quality": 1-5, "step_efficiency": 1-5, "tool_selection": 1-5,
             "result_completeness": 1-5, "error_recovery": 1-5},
  "issues": [{"severity": "high|medium|low", "dimension": "维度key", "desc": "≤60字"}],
  "optimization_suggestions": ["可执行的具体改进建议，无则空数组，最多3条"],
  "rationale": "≤120字总评"
}"""


def _truncate(text: str | None, limit: int) -> str:
    if not text:
        return ""
    text = str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f"…（共{len(text)}字）"


def _node_line(i: int, node: Any) -> str:
    if isinstance(node, dict):
        get = node.get
    else:
        def get(k, d=None):
            return getattr(node, k, d)
    ntype = get("node_type", "?")
    action = get("action") or ""
    ok = get("success")
    content = _truncate(get("content"), 240)
    params = get("params") or {}
    param_keys = sorted(params.keys())[:8] if isinstance(params, dict) else []
    flags = []
    if action:
        flags.append(str(action))
    if ok is False:
        flags.append("FAIL")
    meta = get("meta_data") or {}
    dur = meta.get("duration_ms") if isinstance(meta, dict) else None
    if dur is not None:
        flags.append(f"{dur}ms")
    flag_s = " ".join(flags)
    key_s = ",".join(param_keys)
    return f"[{i}] {ntype} | {flag_s} | {content} | params:{key_s}"


def _compact_nodes(nodes: Sequence[Any], *, head: int = 40, tail: int = 20) -> str:
    total = len(nodes)
    if total <= head + tail:
        lines = [_node_line(i + 1, n) for i, n in enumerate(nodes)]
    else:
        omitted = total - head - tail
        lines = [_node_line(i + 1, n) for i, n in enumerate(nodes[:head])]
        lines.append(f"… 省略 {omitted} 个节点 …")
        start = total - tail
        lines.extend(_node_line(start + j + 1, n) for j, n in enumerate(nodes[start:]))
    return "\n".join(lines)


def _events_summary(events: Sequence[dict]) -> str:
    llm = [e for e in events if e.get("event") == "llm_call"]
    tools = [e for e in events if e.get("event") == "tool_call"]
    denies = [e for e in events if e.get("event") == "guard_deny"]
    fails = [e for e in tools if not e.get("ok", True)]
    parts = [
        f"llm_call={len(llm)}, tool_call={len(tools)}(失败{len(fails)}), guard_deny={len(denies)}",
    ]
    if fails:
        details = [
            f"  - {e.get('tool')} err={e.get('error_code')} {e.get('duration_ms')}ms"
            for e in fails[:5]
        ]
        parts.append("失败工具调用(前5):\n" + "\n".join(details))
    return "\n".join(parts)


def _metrics_snapshot(m: TaskMetrics) -> str:
    fields = [
        "prompt_tokens", "completion_tokens", "llm_calls", "cost",
        "step_total", "step_actions", "iterations", "wall_time_s",
        "tool_calls", "tool_fails", "tool_failure_rate", "tool_denies",
        "dup_action_ratio", "max_consecutive_same_action", "result_repeat_ratio",
        "task_status",
    ]
    pairs = [f"{f}={getattr(m, f)}" for f in fields if getattr(m, f) is not None]
    return " ".join(pairs)


def build_trace_digest(
    case: CaseResult,
    nodes: Sequence[Any] = (),
    events: Sequence[dict] = (),
) -> str:
    """构建 judge 输入：任务 + 最终回答 + 节点序列 + 事件摘要 + 硬指标快照。"""
    parts = [
        "【任务】" + _truncate(case.task_text or "(无任务原文)", 500),
        "【最终回答】" + _truncate(case.final_answer or "(无)", 1500),
        "【客观指标快照】(阈值合规已由系统判定，你只需评过程与产出质量)",
        _metrics_snapshot(case.metrics),
        "【事件流摘要】",
        _events_summary(events),
        "【过程节点序列】(type | action/flags | content | params键)",
        _compact_nodes(nodes) if nodes else "(无节点数据)",
    ]
    return "\n\n".join(parts)


def build_messages(case: CaseResult, digest: str) -> list[dict]:
    """组装 chat messages（system 说明 rubric + user 给 trace）。"""
    system = (
        "你是 Agent 执行质量评审专家（LLM-as-the-judge）。"
        "按 rubric 给 5 个维度打 1-5 分（整数），指出问题并给出可执行的优化建议。\n"
        f"评审维度：\n{RUBRIC_DIMENSIONS}\n"
        "打分标准：5=优秀 4=良好 3=合格 2=较差 1=严重缺陷。"
        "严格、客观；过程有明显空转/绕路要扣分并在 issues 中说明。\n"
        f"{OUTPUT_SCHEMA}"
    )
    user = (
        f"【case】{case.id} {case.name}\n"
        f"【session】{case.session_id or '-'}\n\n"
        f"{digest}"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
