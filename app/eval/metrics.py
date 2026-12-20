"""客观指标计算（M1–M18）——全部纯函数，可脱离 DB/LLM 单测。

数据源：
- JSONL events（llm_call / tool_call / guard_deny）
- DB execution_nodes / tasks / action_journal（由 collector 转为轻量 dict 或 ORM）
- session_contexts.context_usage（cost 回退）

循环/冗余指标与运行时 LoopDetector（app/agent/state.py）同源对齐：
exact-loop 语义一致（连续同指纹 ≥3 才算迹象），指标侧阈值留裕度。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Sequence

from app.eval.schemas import TaskMetrics

# 节点/任务轻量类型提示（避免 metrics 依赖 ORM，单测可传 dict）
NodeLike = Any  # ExecutionNode 或 {"node_type":..., "action":..., ...}


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """兼容 ORM 属性与 dict 两种输入。"""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def action_fingerprint(action: str | None, params: Any) -> str:
    """动作指纹：(action, sha256(归一化 params))。

    JSONL 侧 params 只有 digest，DB 侧有全文——本函数统一吃「已归一化的
    params 序列化串」，由调用方决定口径。
    """
    try:
        raw = json.dumps(params, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        raw = str(params)
    h = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"{action or ''}:{h}"


def _percentile(values: Sequence[float], p: float) -> float | None:
    """最近秩百分位（p ∈ 0..1），空序列返回 None。"""
    if not values:
        return None
    data = sorted(values)
    if len(data) == 1:
        return float(data[0])
    k = max(0, min(len(data) - 1, int(round(p * (len(data) - 1)))))
    return float(data[k])


def _node_fingerprint(node: NodeLike) -> str:
    action = _get(node, "action")
    params = _get(node, "params")
    # dict 输入时 params 可能已是 JSON 字符串
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except json.JSONDecodeError:
            pass
    return action_fingerprint(action, params)


def compute_dup_metrics(nodes: Sequence[NodeLike]) -> tuple[float | None, int | None, float | None]:
    """冗余/循环三指标。

    返回 (dup_action_ratio, max_consecutive_same_action, result_repeat_ratio)。
    - dup_action_ratio：next_moves 指纹重复占比 = (count-1 之和) / step_actions
    - max_consecutive_same_action：最长连续相同指纹长度
    - result_repeat_ratio：observation result 完全相同 JSON 的
      （最大重复次数 - 1，下限 0）/ observation 总数；无 observation 返回 None
    """
    # result 重复（observation 节点，与 action 无关，独立计算）
    obs = [n for n in nodes if _get(n, "node_type") == "observation"]
    result_repeat: float | None = None
    if obs:
        rcounts: dict[str, int] = {}
        for n in obs:
            result = _get(n, "result")
            try:
                key = json.dumps(result, ensure_ascii=False, sort_keys=True, default=str)
            except (TypeError, ValueError):
                key = str(result)
            rcounts[key] = rcounts.get(key, 0) + 1
        max_rep = max(rcounts.values())
        result_repeat = round(max(max_rep - 1, 0) / len(obs), 4)

    actions = [n for n in nodes if _get(n, "node_type") == "next_moves"]
    if not actions:
        return None, None, result_repeat

    fps = [_node_fingerprint(n) for n in actions]
    # 重复占比
    counts: dict[str, int] = {}
    for f in fps:
        counts[f] = counts.get(f, 0) + 1
    dup_extra = sum(c - 1 for c in counts.values() if c > 1)
    dup_ratio = round(dup_extra / len(fps), 4) if fps else None

    # 最长连续相同
    max_run = 1
    run = 1
    for i in range(1, len(fps)):
        if fps[i] == fps[i - 1]:
            run += 1
            max_run = max(max_run, run)
        else:
            run = 1

    return dup_ratio, max_run, result_repeat


def compute_metrics(
    *,
    nodes: Sequence[NodeLike] = (),
    events: Sequence[dict] = (),
    task: Any = None,
    journal: Sequence[NodeLike] = (),
    ctx_usage: dict[str, Any] | None = None,
    turn: str = "all",
) -> TaskMetrics:
    """从采集数据计算全部客观指标。

    - nodes: execution_nodes（ORM 或 dict）
    - events: JSONL 事件列表（已按 ts 升序）
    - task: TaskModel | dict | None
    - journal: action_journal 行
    - ctx_usage: session_contexts.context_usage（cost 回退）
    """
    m = TaskMetrics()

    # ---------- JSONL：token / llm ----------
    llm_calls = [e for e in events if e.get("event") == "llm_call"]
    tool_calls = [e for e in events if e.get("event") == "tool_call"]
    guard_denies = [e for e in events if e.get("event") == "guard_deny"]

    if llm_calls:
        m.has_jsonl = True
        m.llm_calls = len(llm_calls)
        m.prompt_tokens = int(sum(e.get("prompt_tokens") or 0 for e in llm_calls))
        m.completion_tokens = int(sum(e.get("completion_tokens") or 0 for e in llm_calls))
        m.cost = round(float(sum(e.get("cost") or 0 for e in llm_calls)), 6)
        latencies = [float(e.get("latency_ms") or 0) for e in llm_calls]
        p95 = _percentile(latencies, 0.95)
        m.llm_latency_p95_ms = round(p95, 1) if p95 is not None else None

    # cost 回退：JSONL 无 llm_call 时用 session_contexts 累计
    if not llm_calls and ctx_usage:
        billed = ctx_usage.get("billed_cost")
        if billed is not None:
            try:
                m.cost = round(float(billed), 6)
            except (TypeError, ValueError):
                pass

    # ---------- JSONL：工具 ----------
    if tool_calls:
        m.has_jsonl = True
        fails = [e for e in tool_calls if not e.get("ok", True)]
        m.tool_calls = len(tool_calls)
        m.tool_fails = len(fails)
        m.tool_failure_rate = round(len(fails) / len(tool_calls), 4)
        durs = [float(e.get("duration_ms") or 0) for e in tool_calls]
        m.tool_duration_ms_max = round(max(durs), 1) if durs else None
        p95d = _percentile(durs, 0.95)
        m.tool_duration_ms_p95 = round(p95d, 1) if p95d is not None else None
        if guard_denies:
            m.tool_denies = len(guard_denies)
            denom = len(tool_calls) + len(guard_denies)
            m.guard_deny_rate = round(len(guard_denies) / denom, 4)
        else:
            m.tool_denies = 0
            m.guard_deny_rate = 0.0
    elif guard_denies:
        m.has_jsonl = True
        m.tool_denies = len(guard_denies)

    # ---------- DB：步骤 ----------
    if nodes:
        m.has_db = True
        m.step_total = len(nodes)
        actions = [n for n in nodes if _get(n, "node_type") == "next_moves"]
        m.step_actions = len(actions)
        iters = [_get(n, "iteration", 0) or 0 for n in nodes]
        m.iterations = max(iters) + 1 if iters else None

        # wall_time 见下方统一计算（DB 节点窗口不可靠，历史数据跨天会虚高）

        dup, consec, rrep = compute_dup_metrics(nodes)
        m.dup_action_ratio = dup
        m.max_consecutive_same_action = consec
        m.result_repeat_ratio = rrep

    # ---------- wall_time（统一计算） ----------
    # 优先 tasks.execution_time（权威、单次执行口径）；
    # 其次 JSONL 按 turn 分段（ts 空档 >120s 切分）求和——段内是连续执行，
    # 跨段是不同 turn 的间隔，不应计入；不用 DB 节点 created_at 窗口
    # （历史数据节点跨天写入会虚高）。
    task_time = _get(task, "execution_time") if task is not None else None
    if task_time is not None:
        try:
            m.wall_time_s = round(float(task_time), 1)
        except (TypeError, ValueError):
            m.wall_time_s = None
    if m.wall_time_s is None and events:
        spans: list[float] = []
        seg_start = events[0].get("ts") or 0
        prev = seg_start
        for e in events[1:]:
            ts = e.get("ts") or 0
            if ts - prev > 120:
                spans.append(prev - seg_start)
                seg_start = ts
            prev = ts
        spans.append(prev - seg_start)
        total_span = sum(s for s in spans if s > 0)
        if total_span > 0:
            m.wall_time_s = round(total_span, 1)

    # ---------- DB：状态 ----------
    status = _get(task, "status") if task is not None else None
    if status:
        m.task_status = status
    elif nodes:
        m.task_status = "completed" if any(_get(n, "is_final") for n in nodes) else "unknown"

    if journal:
        anomalies = sum(
            1
            for j in journal
            if _get(j, "status") in ("failed", "ambiguous", "running")
        )
        # running 残留：只在任务已结束时算异常——由调用方传入的 journal 已是
        # 事后快照，此处保守计入，阈值 max_journal_anomalies 默认 0
        m.journal_anomalies = anomalies
    elif journal is not None and nodes:
        m.journal_anomalies = 0

    return m


def build_timeline(nodes: Sequence[NodeLike], *, limit: int = 30) -> list[str]:
    """压缩过程时间线（Markdown 单任务卡用）：`[i] type action ok 16ms`。"""
    lines: list[str] = []
    total = len(nodes)
    shown = nodes if total <= limit else list(nodes[: limit // 2]) + list(nodes[-(limit - limit // 2) :])
    omitted = total - len(shown)
    for i, n in enumerate(shown):
        idx = i if total <= limit else (i if i < limit // 2 else total - (len(shown) - i))
        ntype = _get(n, "node_type", "?")
        action = _get(n, "action") or ""
        ok = _get(n, "success")
        meta = _get(n, "meta_data") or {}
        dur = meta.get("duration_ms") if isinstance(meta, dict) else None
        flags = []
        if action:
            flags.append(str(action))
        if ok is False:
            flags.append("FAIL")
        elif ok is True and ntype == "next_moves":
            flags.append("ok")
        if dur is not None:
            flags.append(f"{dur}ms")
        lines.append(f"[{idx + 1}] {ntype} {' '.join(flags)}".rstrip())
    if omitted > 0:
        lines.insert(limit // 2, f"… 省略 {omitted} 个节点 …")
    return lines
