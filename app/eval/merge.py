"""硬阈值 + LLM rubric 两层合并判定。

语义（对齐用户口径）：
- 达标        = verdict.status == "pass"
- 不达标      = verdict.status == "fail"（必须先修 reasons 再复测）
- 可继续优化  = verdict.optimizable + judge.optimization_suggestions[]
"""

from __future__ import annotations

from app.eval.schemas import HardResult, JudgeResult, Verdict

# 违规里属「可调优类」的指标（fail 时也可标 optimizable）——
# 与「能力/正确性失败」（require_completed、task_status）相对
_TUNABLE_METRICS = {
    "max_prompt_tokens",
    "max_completion_tokens",
    "max_llm_calls",
    "max_cost",
    "max_step_total",
    "max_step_actions",
    "max_iterations",
    "max_tool_failure_rate",
    "max_dup_action_ratio",
    "max_consecutive_same_action",
    "max_result_repeat",
    "max_wall_time_s",
    "max_llm_latency_p95_ms",
}


def merge_verdict(
    hard: HardResult,
    judge: JudgeResult,
    *,
    rubric_min_avg: float = 3.0,
    require_judge: bool = False,
    has_soft_warnings: bool = False,
) -> Verdict:
    """合并两层结论为最终 verdict。"""
    reasons: list[str] = []

    hard_pass = hard.passed
    for v in hard.violations:
        reasons.append(f"硬阈值违规 {v.metric}={v.value} (limit {v.op} {v.limit})")

    # rubric 层
    rubric_pass: bool | None = None
    if judge.status == "ok" and judge.score_avg is not None:
        no_high = not any(i.severity == "high" for i in judge.issues)
        rubric_pass = judge.score_avg >= rubric_min_avg and no_high
        if not rubric_pass:
            if judge.score_avg < rubric_min_avg:
                reasons.append(f"rubric 均分 {judge.score_avg} < {rubric_min_avg}")
            if not no_high:
                highs = [i.desc for i in judge.issues if i.severity == "high"]
                reasons.append("高严重度问题: " + "; ".join(highs[:3]))
    elif judge.status == "error":
        reasons.append(f"judge 执行失败: {judge.error or 'unknown'}")
    # status == skipped → rubric_pass 保持 None

    # status 判定
    if not hard_pass:
        status = "fail"
    elif rubric_pass is False:
        status = "fail"
    elif rubric_pass is True:
        status = "pass"
    else:  # rubric_pass is None（judge skipped/error）
        if require_judge:
            status = "fail"
            if judge.status != "error":
                reasons.append("judge_unavailable（--require-judge）")
        else:
            status = "pass_unverified"

    # optimizable
    optimizable = False
    if judge.status == "ok" and judge.optimization_suggestions:
        optimizable = True
    elif status in ("pass", "pass_unverified") and has_soft_warnings:
        optimizable = True
    elif status == "fail":
        # 违规项中只要有一条属可调优类 → 有优化空间
        if any(v.metric in _TUNABLE_METRICS for v in hard.violations):
            optimizable = True

    return Verdict(
        status=status,
        optimizable=optimizable,
        reasons=reasons,
        rubric_min_avg=rubric_min_avg,
    )
