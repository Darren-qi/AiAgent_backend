"""硬阈值加载与评估。

合并优先级：case 内 `thresholds:` > thresholds.local.yaml（可选） > thresholds.default.yaml。

评估原则：数据缺失（指标为 None）→ 跳过该项不判，记入 skipped；
任一 hard 违规 → passed=false。soft 只产 warnings 不进门禁。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from app.eval.schemas import HardResult, TaskMetrics, Violation

# 与 app/eval/__init__ 同源：app/eval/thresholds.py → parents[2] = 仓库根
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_THRESHOLDS_PATH = REPO_ROOT / "evals" / "thresholds.default.yaml"

# hard 项：metric → 比较方式
#   max: 实测 > limit 违规
#   min: 实测 < limit 违规
#   req_bool: 指标必须为 True（require_completed）
HARD_OPS: dict[str, str] = {
    "max_prompt_tokens": "max",
    "max_completion_tokens": "max",
    "max_llm_calls": "max",
    "max_cost": "max",
    "max_step_total": "max",
    "max_step_actions": "max",
    "max_iterations": "max",
    "max_tool_failure_rate": "max",
    "max_tool_denies": "max",
    "max_guard_deny_rate": "max",
    "max_dup_action_ratio": "max",
    "max_consecutive_same_action": "max",
    "max_result_repeat": "max",
    "max_wall_time_s": "max",
    "max_journal_anomalies": "max",
    "max_llm_latency_p95_ms": "max",
    "require_completed": "req_bool",
}

# 阈值键 → 指标字段名（max_xxx 对应 metrics.xxx）
_THR_TO_METRIC: dict[str, str] = {
    "max_prompt_tokens": "prompt_tokens",
    "max_completion_tokens": "completion_tokens",
    "max_llm_calls": "llm_calls",
    "max_cost": "cost",
    "max_step_total": "step_total",
    "max_step_actions": "step_actions",
    "max_iterations": "iterations",
    "max_tool_failure_rate": "tool_failure_rate",
    "max_tool_denies": "tool_denies",
    "max_guard_deny_rate": "guard_deny_rate",
    "max_dup_action_ratio": "dup_action_ratio",
    "max_consecutive_same_action": "max_consecutive_same_action",
    "max_result_repeat": "result_repeat_ratio",
    "max_wall_time_s": "wall_time_s",
    "max_journal_anomalies": "journal_anomalies",
    "max_llm_latency_p95_ms": "llm_latency_p95_ms",
}

# require_completed → 指标：task_status == "completed" 或存在 is_final
_COMPLETED_OK = "completed"

# soft 预警键 → 指标字段
_SOFT_TO_METRIC: dict[str, str] = {
    "warn_llm_calls": "llm_calls",
    "warn_tool_duration_p95_ms": "tool_duration_ms_p95",
    "warn_prompt_tokens": "prompt_tokens",
}

# soft 预警键
_SOFT_OPS: dict[str, str] = {k: "max" for k in _SOFT_TO_METRIC}


def _read_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def load_thresholds(
    *,
    default_path: Path | None = None,
    local_path: Path | None = None,
    override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """三层合并：default → local → override（case 内）。"""
    base = _read_yaml(default_path or DEFAULT_THRESHOLDS_PATH)
    local = _read_yaml(local_path or (DEFAULT_THRESHOLDS_PATH.parent / "thresholds.local.yaml"))
    merged: dict[str, Any] = {"hard": {}, "soft": {}}
    for src in (base, local, override or {}):
        if not src:
            continue
        for section in ("hard", "soft"):
            vals = src.get(section)
            if isinstance(vals, dict):
                merged[section].update(vals)
        # 顶层平铺的 hard 键也接受（case 里直接写 max_prompt_tokens: ...）
        for k, v in src.items():
            if k in HARD_OPS or k in _SOFT_OPS:
                if k in HARD_OPS:
                    merged["hard"][k] = v
                else:
                    merged["soft"][k] = v
    return merged


def _metric_value(m: TaskMetrics, thr_key: str) -> float | None:
    """取指标实测值；require_completed 特殊处理。"""
    if thr_key == "require_completed":
        if m.task_status is not None:
            return 1.0 if m.task_status == _COMPLETED_OK else 0.0
        return None  # 无状态信息 → 跳过
    field = _THR_TO_METRIC.get(thr_key) or _SOFT_TO_METRIC.get(thr_key)
    if field is None:
        return None
    val = getattr(m, field, None)
    return float(val) if val is not None else None


def evaluate_hard(metrics: TaskMetrics, thresholds: dict[str, Any]) -> HardResult:
    """硬阈值评估。数据缺失项跳过并记 skipped。"""
    result = HardResult()
    hard = thresholds.get("hard") or {}
    soft = thresholds.get("soft") or {}

    for key, limit in hard.items():
        op = HARD_OPS.get(key, "max")
        value = _metric_value(metrics, key)

        if op == "req_bool":
            # require_completed：task_status 缺失 → 跳过
            if value is None:
                result.skipped.append(key)
                continue
            if value < 1.0:
                result.violations.append(
                    Violation(
                        metric="task_status",
                        value=0.0,
                        limit=1.0,
                        op="req",
                    )
                )
            continue

        if value is None:
            result.skipped.append(key)
            continue
        try:
            limit_f = float(limit)
        except (TypeError, ValueError):
            continue
        if op == "max" and value > limit_f:
            result.violations.append(Violation(metric=key, value=value, limit=limit_f, op="max"))
        elif op == "min" and value < limit_f:
            result.violations.append(Violation(metric=key, value=value, limit=limit_f, op="min"))

    # soft 预警
    for key, limit in soft.items():
        op = _SOFT_OPS.get(key, "max")
        value = _metric_value(metrics, key)
        if value is None:
            continue
        try:
            limit_f = float(limit)
        except (TypeError, ValueError):
            continue
        if op == "max" and value > limit_f:
            result.warnings.append(f"{key}={value} 超预警线 {limit_f}")

    result.passed = not result.violations
    return result
