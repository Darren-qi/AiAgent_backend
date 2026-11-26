"""批量评测管线编排：采集 → 硬阈值 → judge → 合并 → 汇总 → Report。

run_eval.py 的核心入口 evaluate_cases 在此；judge 可整体关闭（--no-judge），
受 --max-judge 限制时超出的 case 记 skipped。
"""

from __future__ import annotations

import logging
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from app.eval.aggregate import aggregate
from app.eval.cases import EvalCase
from app.eval.judge.client import run_judge
from app.eval.merge import merge_verdict
from app.eval.runner import run_case
from app.eval.schemas import CaseResult, JudgeResult, Report, ReportMeta
from app.eval.thresholds import DEFAULT_THRESHOLDS_PATH, evaluate_hard, load_thresholds

logger = logging.getLogger(__name__)


def _git_rev() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            cwd=Path(__file__).resolve().parents[2],
        )
        return out.stdout.strip() or None
    except Exception:  # noqa: BLE001
        return None


async def evaluate_cases(
    cases: Sequence[EvalCase],
    *,
    mode_override: str | None = None,
    base_url: str = "http://127.0.0.1:8000",
    token: str | None = None,
    judge_enabled: bool = True,
    require_judge: bool = False,
    max_judge: int = 0,
    cases_file: str | None = None,
    thresholds_file: str | None = None,
    verbose: bool = False,
) -> Report:
    """对一批 case 跑完整评测管线，返回 Report。token 仅供 run 模式鉴权。"""
    from app.db.session import AsyncSessionLocal

    results: list[CaseResult] = []
    judge_used = 0

    async with AsyncSessionLocal() as db:
        for case in cases:
            if verbose:
                print(f"[eval] ▶ {case.id} ({case.name or '-'})")

            result, nodes, events = await run_case(
                case, db=db, mode=mode_override, base_url=base_url, token=token
            )

            # 采集硬错误 → 直接记 fail（verdict=None 由 aggregate 计入 failed）
            if result.error:
                logger.warning("[eval] case %s 采集/执行错误: %s", case.id, result.error)
                results.append(result)
                continue

            # 硬阈值
            thr = load_thresholds(
                default_path=Path(thresholds_file) if thresholds_file else None,
                override=case.effective_thresholds(),
            )
            result.hard = evaluate_hard(result.metrics, thr)

            # judge 层
            rubric_min_avg = float((case.rubric or {}).get("min_avg", 3.0))
            if not judge_enabled:
                result.judge = JudgeResult(status="skipped")
            elif max_judge and judge_used >= max_judge:
                result.judge = JudgeResult(status="skipped")
            else:
                if judge_enabled:
                    judge_used += 1
                result.judge = await run_judge(
                    result,
                    nodes=nodes,
                    events=events,
                    enabled=True,
                )
                # 回填 rubric_pass（merge 也会计，这里保持字段一致便于报告）
                if result.judge.status == "ok" and result.judge.score_avg is not None:
                    no_high = not any(i.severity == "high" for i in result.judge.issues)
                    result.judge.rubric_pass = (
                        result.judge.score_avg >= rubric_min_avg and no_high
                    )

            # 合并判定
            result.verdict = merge_verdict(
                result.hard,
                result.judge,
                rubric_min_avg=rubric_min_avg,
                require_judge=require_judge,
                has_soft_warnings=bool(result.hard.warnings),
            )
            if verbose:
                v = result.verdict
                mark = {"pass": "✅", "fail": "❌", "pass_unverified": "⚠️"}.get(
                    v.status, "?"
                )
                print(
                    f"[eval] {mark} {case.id} verdict={v.status} "
                    f"hard={'ok' if result.hard.passed else 'NG'} "
                    f"score={result.judge.score_avg} optimizable={v.optimizable}"
                )
            results.append(result)

    summary = aggregate(results)
    meta = ReportMeta(
        generated_at=datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        git_rev=_git_rev(),
        mode=mode_override or "replay",
        cases_file=cases_file,
        thresholds_file=thresholds_file or str(DEFAULT_THRESHOLDS_PATH),
        judge_enabled=judge_enabled,
        require_judge=require_judge,
        base_url=base_url if (mode_override == "run") else None,
    )
    return Report(meta=meta, summary=summary, cases=results)
