"""任务成功收尾经验落库（B3-P0，2026-12-19）

任务成功收尾处幂等落 1 条经验：
- 幂等去重：同 task / 同摘要（description）已存在 → 只加 success_count，不重复写；
- 失败绝不抛（收尾主链不被经验库故障阻塞），返回 None。

检索/写入全程无 LLM 调用（用户铁律，见 docs/RiffCode项目实现细节梳理.md §11 B3）。
"""

from __future__ import annotations

import hashlib
import logging
from datetime import datetime
from typing import Any

from app.agent.experience.base import Experience

logger = logging.getLogger(__name__)


async def record_task_experience(
    task: str,
    task_type: str = "general",
    description: str | None = None,
    solution: str = "",
    steps: list[dict[str, Any]] | None = None,
    metadata: dict[str, Any] | None = None,
    store: Any | None = None,
) -> str | None:
    """落 1 条成功经验（幂等）。返回经验 id；失败返回 None。"""
    try:
        if store is None:
            from app.agent.experience.store_factory import get_experience_store

            store = get_experience_store()

        task = (task or "").strip()
        if not task:
            return None
        summary = (description or f"任务: {task[:200]}；成功完成").strip()
        solution_text = (solution or "").strip()

        # ---- 幂等去重：同 task / 同摘要不重复写，只加成功次数 ----
        for existing in await store.find_by_task(task):
            if (
                existing.task == task
                or (existing.description or "").strip() == summary
            ):
                await store.increment_success(existing.id)
                logger.info(
                    f"[ExperienceRecorder] 同任务经验已存在，累计成功次数: {existing.id}"
                )
                return existing.id
        # 摘要查重（同摘要不同 task）：默认 find_by_task 按 task 查，再补一次摘要比对
        for existing in await store.find_by_task(summary):
            if (existing.description or "").strip() == summary:
                await store.increment_success(existing.id)
                return existing.id

        exp_id = hashlib.sha1(
            f"{task}|{summary}".encode("utf-8", "ignore")
        ).hexdigest()[:16]
        experience = Experience(
            id=exp_id,
            task=task[:500],
            task_type=(task_type or "general")[:50],
            description=summary,
            solution=solution_text,
            steps=steps or [],
            success=True,
            created_at=datetime.now(),
            success_count=1,
            metadata=metadata or {},
        )
        saved = await store.save(experience)
        logger.info(f"[ExperienceRecorder] 任务成功经验已落库: {saved}")
        return saved

    except Exception as e:
        logger.warning(f"[ExperienceRecorder] 落经验失败（忽略，不阻塞收尾）: {e}")
        return None
