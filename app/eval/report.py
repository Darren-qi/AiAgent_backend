"""评测报告渲染：JSON（机器可读，CI 断言）+ Markdown（人读）。

同一 Report 模型同源渲染，避免两套口径。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from app.eval.schemas import CaseResult, Report

# 违规指标中文名（Markdown 表用）
_METRIC_LABELS = {
    "max_prompt_tokens": "prompt tokens",
    "max_completion_tokens": "completion tokens",
    "max_llm_calls": "LLM 调用次数",
    "max_cost": "成本",
    "max_step_total": "总步数",
    "max_step_actions": "动作步数",
    "max_iterations": "迭代轮数",
    "max_tool_failure_rate": "工具失败率",
    "max_tool_denies": "守卫拒绝数",
    "max_guard_deny_rate": "守卫拒绝率",
    "max_dup_action_ratio": "重复动作占比",
    "max_consecutive_same_action": "最长连续相同动作",
    "max_result_repeat": "结果重复占比",
    "max_wall_time_s": "墙钟时间(s)",
    "max_journal_anomalies": "journal 异常数",
    "max_llm_latency_p95_ms": "LLM 延迟 p95(ms)",
    "require_completed": "任务必须完成",
}


def render_json(report: Report) -> str:
    return json.dumps(
        report.model_dump(),
        ensure_ascii=False,
        indent=2,
        default=str,
    )


def _verdict_mark(status: str | None) -> str:
    return {"pass": "✅ pass", "fail": "❌ fail", "pass_unverified": "⚠️ unverified"}.get(
        status or "", "—"
    )


def _fmt(v: object) -> str:
    if v is None:
        return "—"
    if isinstance(v, float):
        if abs(v) >= 1000:
            return f"{v:,.0f}"  # 大数用千分位，避免 9.934e+04
        if v != 0 and abs(v) < 0.01:
            return f"{v:.6g}"
        return f"{v:.4g}"
    return str(v)


def render_markdown(report: Report) -> str:
    m = report.meta
    s = report.summary
    lines: list[str] = []
    lines.append("# Agent 评测报告")
    lines.append("")
    lines.append(
        f"- 生成时间: {m.generated_at} ｜ git: `{m.git_rev or '-'}` ｜ 模式: **{m.mode}**"
    )
    lines.append(
        f"- 阈值: `{m.thresholds_file}` ｜ case: `{m.cases_file or '-'}` "
        f"｜ judge: {'开' if m.judge_enabled else '关'}"
        f"{'（require）' if m.require_judge else ''} ｜ prompt: {m.prompt_version}"
    )
    lines.append("")

    # 三色汇总
    lines.append("## 汇总")
    lines.append("")
    lines.append(
        f"| 总数 | pass | fail | unverified | 可优化 | 数据不全 | judge错误 |"
    )
    lines.append("|---|---|---|---|---|---|---|")
    lines.append(
        f"| {s.total} | {s.passed} | {s.failed} | {s.pass_unverified} "
        f"| {s.optimizable_count} | {s.incomplete_data} | {s.judge_errors} |"
    )
    lines.append("")
    rates = []
    if s.hard_pass_rate is not None:
        rates.append(f"hard 通过率 {s.hard_pass_rate:.0%}")
    if s.rubric_pass_rate is not None:
        rates.append(f"rubric 通过率 {s.rubric_pass_rate:.0%}")
    if s.verdict_pass_rate is not None:
        rates.append(f"verdict 通过率 {s.verdict_pass_rate:.0%}")
    if s.judge_score_avg is not None:
        rates.append(f"judge 均分 {s.judge_score_avg}")
    if rates:
        lines.append(" ｜ ".join(rates))
        lines.append("")

    # 每 case 汇总表
    lines.append("## Case 一览")
    lines.append("")
    lines.append("| id | name | verdict | hard | score | tokens | steps | tool_fail | 违规/问题 |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for c in report.cases:
        v = c.verdict.status if c.verdict else "—"
        hard = "✅" if c.hard.passed else "❌"
        score = _fmt(c.judge.score_avg)
        tokens = _fmt(c.metrics.prompt_tokens)
        steps = _fmt(c.metrics.step_actions)
        tf = _fmt(c.metrics.tool_failure_rate)
        issues = []
        for viol in c.hard.violations[:2]:
            issues.append(f"{viol.metric}>{viol.limit}")
        if c.judge.issues:
            issues.append(f"{len(c.judge.issues)} issues")
        if c.error:
            issues.append(c.error[:40])
        lines.append(
            f"| {c.id} | {c.name or '-'} | {_verdict_mark(v)} | {hard} "
            f"| {score} | {tokens} | {steps} | {tf} | {'; '.join(issues) or '-'} |"
        )
    lines.append("")

    # 指标分位
    if s.metrics_agg:
        lines.append("## 批量指标分位")
        lines.append("")
        lines.append("| 指标 | mean | p95 | max |")
        lines.append("|---|---|---|---|")
        for field, agg in s.metrics_agg.items():
            lines.append(
                f"| {field} | {_fmt(agg.mean)} | {_fmt(agg.p95)} | {_fmt(agg.max)} |"
            )
        lines.append("")

    # 单任务卡
    lines.append("## 单任务详情")
    for c in report.cases:
        lines.append("")
        lines.append(f"### {c.id} {c.name or ''}")
        lines.append("")
        lines.append(
            f"- session: `{c.session_id or '-'}` ｜ mode: {c.mode}"
            + (f" ｜ source: {c.source}" if c.source else "")
        )
        if c.task_text:
            lines.append(f"- 任务: {c.task_text[:200]}")
        vstatus = c.verdict.status if c.verdict else "—"
        opt = "，**可继续优化**" if c.verdict and c.verdict.optimizable else ""
        lines.append(f"- 结论: **{_verdict_mark(vstatus)}**{opt}")
        if c.incomplete_data:
            lines.append("- ⚠️ **数据不全**（部分指标缺 JSONL/DB 源，已跳过对应阈值）")
        if c.error:
            lines.append(f"- ❌ 采集/执行错误: {c.error}")
        lines.append("")

        # 硬阈值对照
        if c.hard.violations or c.hard.skipped or True:
            lines.append("**硬阈值:**")
            lines.append("")
            lines.append("| 指标 | 实测 | 阈值 | 结果 |")
            lines.append("|---|---|---|---|")
            violated = {v.metric for v in c.hard.violations}
            # 展示主要实测值（有违规的必展示）
            shown = set()
            for viol in c.hard.violations:
                label = _METRIC_LABELS.get(viol.metric, viol.metric)
                lines.append(
                    f"| {label} | {_fmt(viol.value)} | {viol.op} {viol.limit} | ❌ |"
                )
                shown.add(viol.metric)
            # 无违规时抽样展示核心指标
            if not c.hard.violations:
                for thr_key in ("max_prompt_tokens", "max_step_actions", "max_tool_failure_rate"):
                    field = thr_key.replace("max_", "", 1)
                    # 映射回 metrics 字段
                    field = {
                        "prompt_tokens": "prompt_tokens",
                        "step_actions": "step_actions",
                        "tool_failure_rate": "tool_failure_rate",
                    }.get(field, field)
                    val = getattr(c.metrics, field, None)
                    if val is not None:
                        lines.append(
                            f"| {_METRIC_LABELS.get(thr_key, thr_key)} | {_fmt(val)} | — | ✅ |"
                        )
            if c.hard.skipped:
                lines.append(
                    f"| （跳过 {len(c.hard.skipped)} 项数据缺失） | — | — | ⚠️ |"
                )
            lines.append("")
            if c.hard.warnings:
                lines.append("soft 预警: " + "；".join(c.hard.warnings))
                lines.append("")

        # verdict reasons
        if c.verdict and c.verdict.reasons:
            lines.append("**不达标原因:**")
            for r in c.verdict.reasons:
                lines.append(f"- {r}")
            lines.append("")

        # judge
        if c.judge.status == "ok" and c.judge.scores:
            sc = c.judge.scores
            lines.append(
                f"**Judge rubric**（model={c.judge.model}"
                + ("，缓存命中" if c.judge.cached else "")
                + f"）: avg **{c.judge.score_avg}**"
            )
            lines.append("")
            lines.append(
                f"| plan | efficiency | tool | completeness | recovery |"
            )
            lines.append("|---|---|---|---|---|")
            lines.append(
                f"| {sc.plan_quality} | {sc.step_efficiency} | {sc.tool_selection} "
                f"| {sc.result_completeness} | {sc.error_recovery} |"
            )
            lines.append("")
            if c.judge.rationale:
                lines.append(f"> {c.judge.rationale}")
                lines.append("")
            if c.judge.issues:
                lines.append("**Issues:**")
                for i in c.judge.issues:
                    lines.append(f"- [{i.severity}] {i.dimension}: {i.desc}")
                lines.append("")
            if c.judge.optimization_suggestions:
                lines.append("**🔧 可继续优化（建议）:**")
                for j, sug in enumerate(c.judge.optimization_suggestions, 1):
                    lines.append(f"{j}. {sug}")
                lines.append("")
        elif c.judge.status == "error":
            lines.append(f"**Judge:** ❌ 执行失败：{c.judge.error}")
            lines.append("")
        elif c.judge.status == "skipped":
            lines.append("**Judge:** 跳过（--no-judge 或超出 --max-judge）")
            lines.append("")

        # 时间线
        if c.timeline:
            lines.append("<details><summary>过程时间线（压缩）</summary>")
            lines.append("")
            lines.append("```")
            lines.extend(c.timeline[:35])
            lines.append("```")
            lines.append("")
            lines.append("</details>")
            lines.append("")

    # 底部
    lines.append("---")
    lines.append("")
    incomplete = [c.id for c in report.cases if c.incomplete_data]
    if incomplete:
        lines.append(f"- ⚠️ 数据不全: {', '.join(incomplete)}")
    jerr = [c.id for c in report.cases if c.judge.status == "error"]
    if jerr:
        lines.append(f"- ❌ judge 失败: {', '.join(jerr)}")
    lines.append(
        "- 复测: `.venv/bin/python run_eval.py --cases "
        f"{report.meta.cases_file or 'evals/cases/smoke.yaml'}{' --no-judge' if not report.meta.judge_enabled else ''}`"
    )
    lines.append("")
    return "\n".join(lines)


def write_reports(report: Report, out_dir: Path) -> dict[str, Path]:
    """写 eval_{ts}.json/.md + latest 拷贝，返回路径字典。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = report.meta.generated_at.replace(":", "").replace("-", "")[:15]
    json_path = out_dir / f"eval_{ts}.json"
    md_path = out_dir / f"eval_{ts}.md"

    json_path.write_text(render_json(report), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")

    # latest 拷贝（方便固定路径引用）
    shutil.copyfile(json_path, out_dir / "latest.json")
    shutil.copyfile(md_path, out_dir / "latest.md")

    return {"json": json_path, "md": md_path}
