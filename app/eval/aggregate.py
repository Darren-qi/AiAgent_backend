"""批量汇总：pass 率、指标分位、judge 均分。"""

from __future__ import annotations

from typing import Sequence

from app.eval.schemas import CaseResult, MetricsAgg, Summary

# 参与分位汇总的指标字段
_AGG_FIELDS = [
    "prompt_tokens",
    "completion_tokens",
    "llm_calls",
    "cost",
    "step_actions",
    "iterations",
    "tool_failure_rate",
    "dup_action_ratio",
    "wall_time_s",
]


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    data = sorted(values)
    if len(data) == 1:
        return round(data[0], 4)
    k = max(0, min(len(data) - 1, int(round(p * (len(data) - 1)))))
    return round(data[k], 4)


def _agg(values: list[float]) -> MetricsAgg:
    if not values:
        return MetricsAgg()
    return MetricsAgg(
        mean=round(sum(values) / len(values), 4),
        p95=_percentile(values, 0.95),
        max=round(max(values), 4),
    )


def aggregate(results: Sequence[CaseResult]) -> Summary:
    """对单 case 结果做批量汇总。"""
    s = Summary(total=len(results))

    hard_passes = 0
    rubric_passes = 0
    rubric_decided = 0
    score_avgs: list[float] = []
    judge_tokens = 0

    for r in results:
        # verdict 统计（verdict 为 None 的采集错误 case 计入 failed）
        if r.verdict is None:
            s.failed += 1
        elif r.verdict.status == "pass":
            s.passed += 1
        elif r.verdict.status == "fail":
            s.failed += 1
        else:  # pass_unverified
            s.pass_unverified += 1

        if r.hard.passed:
            hard_passes += 1
        if r.judge.status == "ok":
            rubric_decided += 1
            if r.judge.rubric_pass:
                rubric_passes += 1
            if r.judge.score_avg is not None:
                score_avgs.append(r.judge.score_avg)
            if r.judge.tokens:
                judge_tokens += int(r.judge.tokens.get("prompt") or 0)
                judge_tokens += int(r.judge.tokens.get("completion") or 0)
        if r.judge.status == "error":
            s.judge_errors += 1
        if r.incomplete_data:
            s.incomplete_data += 1
        if r.verdict and r.verdict.optimizable:
            s.optimizable_count += 1

    if s.total:
        s.hard_pass_rate = round(hard_passes / s.total, 4)
        s.verdict_pass_rate = round(s.passed / s.total, 4)
    if rubric_decided:
        s.rubric_pass_rate = round(rubric_passes / rubric_decided, 4)
    if score_avgs:
        s.judge_score_avg = round(sum(score_avgs) / len(score_avgs), 2)
    s.judge_tokens_total = judge_tokens

    for field in _AGG_FIELDS:
        vals = []
        for r in results:
            v = getattr(r.metrics, field, None)
            if v is not None:
                vals.append(float(v))
        if vals:
            s.metrics_agg[field] = _agg(vals)

    return s
