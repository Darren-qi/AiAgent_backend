"""DB 采集器：execution_nodes / tasks / action_journal / session_contexts。

全部只读；DB 不可达时返回空并由调用方标 incomplete_data，不抛到主流程
（沿用项目铁律：非关键路径失败只降级不阻塞）。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.action_journal import ActionJournal
from app.models.execution_node import ExecutionNode
from app.models.experience import SessionContext, TaskModel

logger = logging.getLogger(__name__)


async def load_execution_nodes(
    db: AsyncSession,
    session_id: str,
    *,
    task_id: str | None = None,
    turn: str = "all",
) -> list[ExecutionNode]:
    """按 session（可选 task）升序加载执行节点。

    turn=last：只取最后一段——以最后一条 is_final 或时间空档切分的近似
    （简化：按 created_at 最大值回溯 120s 窗口；无时间戳时退化为全量）。
    """
    stmt = select(ExecutionNode).where(ExecutionNode.session_id == session_id)
    if task_id:
        stmt = stmt.where(ExecutionNode.task_id == task_id)
    stmt = stmt.order_by(ExecutionNode.id.asc())
    rows = (await db.execute(stmt)).scalars().all()
    if turn != "last" or len(rows) <= 1:
        return list(rows)
    # 末轮窗口：从最后一条往前，created_at 间隔 >120s 截断
    last_ts = rows[-1].created_at
    if last_ts is None:
        return list(rows)
    cutoff_idx = len(rows) - 1
    for i in range(len(rows) - 2, -1, -1):
        ts = rows[i].created_at
        if ts is None or (last_ts - ts).total_seconds() > 120:
            cutoff_idx = i
            break
        cutoff_idx = i
    return list(rows[cutoff_idx:])


async def load_task(
    db: AsyncSession,
    *,
    session_id: str | None = None,
    task_id: str | None = None,
) -> TaskModel | None:
    """取任务行：优先 task_id；否则取该 session 最新一条任务。"""
    if task_id:
        stmt = select(TaskModel).where(TaskModel.task_id == task_id)
    elif session_id:
        stmt = (
            select(TaskModel)
            .where(TaskModel.session_id == session_id)
            .order_by(TaskModel.id.desc())
            .limit(1)
        )
    else:
        return None
    return (await db.execute(stmt)).scalars().first()


async def load_context_usage(db: AsyncSession, session_id: str) -> dict[str, Any] | None:
    """读 session_contexts 的 context_usage KV（billed_* 回退口径）。"""
    stmt = select(SessionContext).where(
        SessionContext.session_id == session_id,
        SessionContext.context_key == "context_usage",
    )
    row = (await db.execute(stmt)).scalars().first()
    if row is None:
        return None
    val = row.context_value
    return val if isinstance(val, dict) else None


async def load_action_journal(
    db: AsyncSession,
    session_id: str,
    *,
    task_id: str | None = None,
) -> list[ActionJournal]:
    """读写操作意图 WAL（journal_anomalies 指标用）。"""
    stmt = select(ActionJournal).where(ActionJournal.session_id == session_id)
    if task_id:
        stmt = stmt.where(ActionJournal.task_id == task_id)
    stmt = stmt.order_by(ActionJournal.id.asc())
    return list((await db.execute(stmt)).scalars().all())


async def load_task_text(
    db: AsyncSession,
    *,
    session_id: str | None = None,
    task_id: str | None = None,
) -> str | None:
    """任务原文（judge prompt 用）。"""
    task = await load_task(db, session_id=session_id, task_id=task_id)
    return task.task if task else None


async def find_latest_run_session(db: AsyncSession, case_id: str) -> str | None:
    """找 run case 上次执行的产物 session（命名 eval_{case_id}_{ts}，取最新）。"""
    from sqlalchemy import desc

    pattern = f"eval_{case_id}_%"
    stmt = (
        select(ExecutionNode.session_id)
        .where(ExecutionNode.session_id.like(pattern))
        .order_by(desc(ExecutionNode.id))
        .limit(1)
    )
    return (await db.execute(stmt)).scalars().first()
