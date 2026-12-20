"""单 case 执行编排：replay 只读采集 / run 先 SSE 跑新任务再采集。

run 模式的 SSE 执行复用根目录 e2e_tree_check.py::post_sse 模式（参数化 BASE），
拿到新 session_id 后走与 replay 完全相同的采集→评分→合并管线。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

from app.eval.cases import EvalCase
from app.eval.collectors import db_collector, trace_collector
from app.eval.metrics import build_timeline, compute_metrics
from app.eval.schemas import CaseResult, TaskMetrics

logger = logging.getLogger(__name__)


def resolve_run_files(case: EvalCase, session_id: str | None) -> list[Path]:
    """replay JSONL 来源选择（Task 18，2026-12-20）。

    case.run_file 指定 → 固定读 evals/snapshots/ 快照（测试刷新 logs/runs
    不再漂移评测基准）；未指定 → find_run_files 取最新（旧行为，向后兼容）。
    """
    if case.run_file:
        snap = Path(__file__).resolve().parents[2] / "evals" / "snapshots" / case.run_file
        if not snap.exists():
            raise FileNotFoundError(
                f"case {case.id} 指定的快照不存在: {snap}"
                "（复制 JSONL 进 evals/snapshots/ 或修正 case 的 run_file）"
            )
        return [snap]
    return trace_collector.find_run_files(session_id)


async def collect_replay(
    case: EvalCase,
    *,
    db: Any,
) -> tuple[CaseResult, list[Any], list[dict]]:
    """只读采集一个 case（DB + JSONL）。

    返回 (CaseResult, nodes, events)——nodes/events 供 judge 构建 trace 摘要。
    """
    result = CaseResult(
        id=case.id,
        name=case.name or case.id,
        session_id=case.session_id,
        task_id=case.task_id,
        mode=case.mode,
        source=case.source,
    )

    session_id = case.session_id
    if not session_id and case.task_id:
        task_row = await db_collector.load_task(db, task_id=case.task_id)
        if task_row is not None:
            session_id = task_row.session_id
            result.session_id = session_id
    if not session_id and case.mode == "run":
        # run case 被 --mode replay 覆盖时：回放它上次 run 的产物 session
        # （execute_run_case 命名规则 eval_{case.id}_{ts}）
        session_id = await db_collector.find_latest_run_session(db, case.id)
        result.session_id = session_id
        if session_id:
            logger.info("[eval] case %s 回放上次 run 产物 session=%s", case.id, session_id)
    if not session_id:
        result.error = "replay 模式需要 session_id / task_id（run case 需先执行过一次）"
        return result, [], []

    # DB 采集（失败降级，不阻塞）
    nodes: list[Any] = []
    task_row = None
    journal: list[Any] = []
    ctx_usage = None
    try:
        nodes = await db_collector.load_execution_nodes(
            db, session_id, task_id=case.task_id, turn=case.turn
        )
        task_row = await db_collector.load_task(db, session_id=session_id, task_id=case.task_id)
        journal = await db_collector.load_action_journal(db, session_id, task_id=case.task_id)
        ctx_usage = await db_collector.load_context_usage(db, session_id)
    except Exception as e:  # noqa: BLE001 - 采集降级
        logger.warning("[eval] DB 采集失败 case=%s: %s", case.id, e)
        result.error = f"DB 采集失败: {e}"

    # JSONL 采集
    events: list[dict] = []
    parse_errors = 0
    run_files = resolve_run_files(case, session_id)
    if run_files:
        events, parse_errors = trace_collector.parse_run_events(run_files)
        if case.turn == "last":
            turns = trace_collector.split_by_turn(events)
            if turns:
                events = turns[-1]

    metrics = compute_metrics(
        nodes=nodes,
        events=events,
        task=task_row,
        journal=journal,
        ctx_usage=ctx_usage,
        turn=case.turn,
    )
    metrics.parse_errors = parse_errors
    result.metrics = metrics
    result.incomplete_data = not (metrics.has_jsonl and metrics.has_db)

    # 任务原文 / 最终回答（judge prompt 用）
    if task_row is not None:
        result.task_text = getattr(task_row, "task", None)
        result.final_answer = getattr(task_row, "result", None)
    if not result.final_answer and nodes:
        for n in reversed(nodes):
            if getattr(n, "is_final", False):
                result.final_answer = getattr(n, "content", None)
                break

    result.timeline = build_timeline(nodes)
    return result, nodes, events


def _extract_token(body: object) -> str | None:
    """兼容两种登录响应：LG 裸 Token {access_token} / AG 信封 {code,data:{token}}。"""
    if not isinstance(body, dict):
        return None
    if body.get("access_token"):
        return str(body["access_token"])
    if body.get("code", 1) == 0:
        data = body.get("data") or {}
        if data.get("token"):
            return str(data["token"])
    return None


async def login_token(
    auth_base: str,
    username: str,
    password: str,
    *,
    provision: bool = True,
) -> str:
    """登录换 JWT；失败时（best effort）自动注册再登录。

    默认打 LG 自己的 /api/v1/auth（自签 token，deps 可验，无需 AG）；
    也兼容 AG 信封格式（--auth-url 指向 :8001/api/v1 时）。
    provision 注册需要 email——用 {username}@eval.local 占位。
    """
    import httpx

    login_url = f"{auth_base.rstrip('/')}/auth/login"
    register_url = f"{auth_base.rstrip('/')}/auth/register"
    payload = {"username_or_email": username, "password": password}

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(login_url, json=payload)
        if resp.status_code < 400:
            token = _extract_token(resp.json())
            if token:
                return token

        if provision:
            # LG 注册：username/email/password；AG 注册字段类似（失败无害）
            # email 域名不能是 IANA 保留域（.local/.test/.example/.invalid 均被拒）
            reg = await client.post(
                register_url,
                json={
                    "username": username,
                    "email": f"{username}@aiagent-eval.com",
                    "password": password,
                    "nickname": "eval-bot",
                },
            )
            if reg.status_code < 400:
                token = _extract_token(reg.json())
                if token:
                    return token
                # LG /register 只回 user 不回 token → 再登录一次
                resp = await client.post(login_url, json=payload)
                if resp.status_code < 400:
                    token = _extract_token(resp.json())
                    if token:
                        return token

        raise RuntimeError(
            f"登录失败 HTTP {resp.status_code}: {resp.text[:200]}"
        )


async def execute_run_case(
    case: EvalCase,
    *,
    base_url: str,
    timeout_s: int | None = None,
    token: str | None = None,
) -> str:
    """run 模式：POST SSE 跑一个真实任务，返回新 session_id。

    独立 HTTP 客户端实现（httpx），事件解析对齐 e2e_tree_check.py::post_sse。
    execute/stream 需要 Bearer token（CurrentUser 依赖）。
    """
    import httpx

    timeout = timeout_s or case.timeout_s
    task_text = case.task
    if not task_text:
        raise ValueError(f"run 模式 case {case.id} 缺少 task 字段")

    session_id = f"eval_{case.id}_{int(time.time())}"
    payload = {"task": task_text, "session_id": session_id}
    headers = {"Accept": "text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream(
            "POST",
            f"{base_url.rstrip('/')}/api/v1/agent/execute/stream",
            json=payload,
            headers=headers,
        ) as resp:
            if resp.status_code >= 400:
                body = await resp.aread()
                raise RuntimeError(f"SSE HTTP {resp.status_code}: {body[:300]!r}")
            # 后端格式：`event: {type}\ndata: {json}\n\n`（见 endpoints/agent.py）
            terminal = None
            current_event: str | None = None
            async for line in resp.aiter_lines():
                if line.startswith("event:"):
                    current_event = line[len("event:"):].strip()
                elif line.startswith("data:") and current_event:
                    data_str = line[len("data:"):].strip()
                    try:
                        data = json.loads(data_str) if data_str else {}
                    except json.JSONDecodeError:
                        data = {"raw": data_str}
                    if current_event in ("complete", "error", "stopped"):
                        terminal = current_event
                        if current_event == "error":
                            msg = json.dumps(data, ensure_ascii=False)[:300]
                            raise RuntimeError(f"任务执行 error: {msg}")
                        break
                    current_event = None
            if terminal is None:
                raise RuntimeError("SSE 流结束但未收到终态事件（complete/error/stopped）")

    return session_id


async def run_case(
    case: EvalCase,
    *,
    db: Any,
    mode: str | None = None,
    base_url: str = "http://127.0.0.1:8000",
    token: str | None = None,
) -> CaseResult:
    """执行一个 case：run 模式先跑任务，再统一走 replay 采集。"""
    effective_mode = mode or case.mode

    if effective_mode == "run":
        try:
            new_sid = await execute_run_case(case, base_url=base_url, token=token)
            case = case.model_copy(update={"session_id": new_sid, "mode": "run"})
            logger.info("[eval] run 模式完成 case=%s session=%s", case.id, new_sid)
        except Exception as e:  # noqa: BLE001 - 执行失败记入 case error
            result = CaseResult(
                id=case.id,
                name=case.name or case.id,
                mode="run",
                source=case.source,
                error=f"run 执行失败: {e}",
            )
            return result, [], []

    return await collect_replay(case, db=db)
