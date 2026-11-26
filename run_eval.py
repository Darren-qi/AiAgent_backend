#!/usr/bin/env python3
"""Agent 离线评测运行器（LLM-as-the-judge，LangGraph 后端专用）。

用法:
    # 单条回放：打印客观指标（Phase 1 快验）
    .venv/bin/python run_eval.py --session-id test_flask_session_20261119_005301

    # 批量回放 + 硬阈值 + 报告（无 LLM）
    .venv/bin/python run_eval.py --cases evals/cases/smoke.yaml --no-judge

    # 全管线（硬阈值 + LLM rubric + 合并判定）
    .venv/bin/python run_eval.py --cases evals/cases/smoke.yaml

    # CI 门禁：judge 必须成功，任一 fail 退出码 1
    .venv/bin/python run_eval.py --cases evals/cases/ci.yaml --require-judge

    # 主动跑新任务（需 :8000 在跑）
    .venv/bin/python run_eval.py --cases evals/cases/smoke.yaml --mode run \
        --base-url http://127.0.0.1:8000

退出码:
    0 = 全部 pass / pass_unverified
    1 = 存在 fail（或 --require-judge 下 judge 不可用）
    2 = 配置 / case 解析错误

边界（2026-11-26 用户确认）：仅覆盖 LangGraph 后端；复用现有落库数据，
执行链路零改动；不评 AutoGen、不评前端、不替代 pytest 黄金集
（黄金集=函数级回归门禁，本评测=任务级质量门禁，两者并列）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

# 保证以仓库根为 cwd 时能 import app（对齐 run_golden.py 的 ROOT 语义）
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="LangGraph agent 离线评测（硬阈值 + LLM rubric）")
    p.add_argument("--cases", type=str, default=None, help="case YAML 路径")
    p.add_argument("--session-id", type=str, default=None, help="单条 replay 调试")
    p.add_argument("--task-id", type=str, default=None, help="单条 replay 调试（按 task）")
    p.add_argument("--thresholds", type=str, default=None, help="阈值 YAML 覆盖")
    p.add_argument("--no-judge", action="store_true", help="只跑硬阈值层")
    p.add_argument("--require-judge", action="store_true", help="judge 不可用视为 fail（CI）")
    p.add_argument("--max-judge", type=int, default=0, help="judge 上限（0=不限）")
    p.add_argument("--mode", choices=["replay", "run"], default=None, help="覆盖 case mode")
    p.add_argument("--base-url", type=str, default="http://127.0.0.1:8000", help="run 模式执行后端地址")
    p.add_argument("--token", type=str, default=None,
                   help="run 模式 JWT（缺省读 EVAL_TOKEN 环境变量，再缺省用账号密码自动登录）")
    p.add_argument("--username", type=str, default=None, help="自动登录用户名（或 EVAL_USERNAME）")
    p.add_argument("--password", type=str, default=None, help="自动登录密码（或 EVAL_PASSWORD）")
    p.add_argument("--auth-url", type=str, default=None,
                   help="登录接口地址（缺省 = {base_url}/api/v1，即 LG 自签；"
                        "也可指 AG http://127.0.0.1:8001/api/v1）")
    p.add_argument("--out", type=str, default=str(ROOT / "evals" / "reports"), help="报告输出目录")
    p.add_argument("--no-report", action="store_true", help="不写报告文件（只打印）")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


async def _main_async(args: argparse.Namespace) -> int:
    from app.eval.cases import CaseFileError, EvalCase, load_case_file
    from app.eval.collectors import db_collector, trace_collector
    from app.eval.metrics import compute_metrics
    from app.eval.runner import collect_replay, run_case
    from app.db.session import AsyncSessionLocal

    # ---------- 单条调试模式 ----------
    if args.session_id or args.task_id:
        case = EvalCase(
            id="DEBUG",
            name="单条调试",
            mode="replay",
            session_id=args.session_id,
            task_id=args.task_id,
        )
        async with AsyncSessionLocal() as db:
            result, _nodes, _events = await collect_replay(case, db=db)
        print(json.dumps(result.model_dump(), ensure_ascii=False, indent=2, default=str))
        return 0

    # ---------- 批量模式 ----------
    if not args.cases:
        print("[eval] 缺少 --cases 或 --session-id，用 -h 查看用法", file=sys.stderr)
        return 2
    try:
        case_file = load_case_file(args.cases)
    except CaseFileError as e:
        print(f"[eval] ❌ {e}", file=sys.stderr)
        return 2

    from app.eval.pipeline import evaluate_cases

    # run 模式鉴权：--token > EVAL_TOKEN > 账号密码自动登录
    # （--mode 覆盖会改写所有 case 的实际模式，以此为准）
    token = args.token or __import__("os").environ.get("EVAL_TOKEN")
    effective_modes = {args.mode} if args.mode else {c.mode for c in case_file.cases}
    if not token and "run" in effective_modes:
        import os

        from app.eval.runner import login_token

        username = args.username or os.environ.get("EVAL_USERNAME")
        password = args.password or os.environ.get("EVAL_PASSWORD")
        if username and password:
            auth_url = args.auth_url or f"{args.base_url.rstrip('/')}/api/v1"
            try:
                token = await login_token(auth_url, username, password)
                if args.verbose:
                    print("[eval] 自动登录成功")
            except Exception as e:  # noqa: BLE001 - 交给 401 报错更清晰
                print(f"[eval] ⚠️ 自动登录失败（将尝试无 token 请求）: {e}", file=sys.stderr)
        else:
            print(
                "[eval] run 模式需要鉴权：--token / EVAL_TOKEN，"
                "或 --username+--password / EVAL_USERNAME+EVAL_PASSWORD",
                file=sys.stderr,
            )
            return 2

    report = await evaluate_cases(
        case_file.cases,
        mode_override=args.mode,
        base_url=args.base_url,
        token=token,
        judge_enabled=not args.no_judge,
        require_judge=args.require_judge,
        max_judge=args.max_judge,
        cases_file=args.cases,
        thresholds_file=args.thresholds,
        verbose=args.verbose,
    )

    # ---------- 输出 ----------
    from app.eval.report import render_json, render_markdown, write_reports

    if not args.no_report:
        paths = write_reports(report, Path(args.out))
        print(f"[eval] 报告: {paths.get('json')} / {paths.get('md')}")
    print(render_json(report))

    fail = report.summary.failed
    if args.require_judge:
        # require_judge 下 judge 不可用/出错 → fail 已在合并阶段计入
        pass
    return 1 if fail else 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        return asyncio.run(_main_async(args))
    except CaseFileError as e:  # 兜底（pipeline 内也可能抛）
        print(f"[eval] ❌ {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("[eval] 中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
