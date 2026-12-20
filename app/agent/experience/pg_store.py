"""PG 经验存储（B3-P0，2026-12-19）

把经验库接到 PG 的 `experiences` 表（模型 `app.models.experience.ExperienceModel`，
建表迁移见 alembic 001_initial，已有表直接复用，无需新迁移）。

检索口径（用户铁律）：**只做子串/关键词匹配（ILIKE），严禁 LLM 逐条打分**——
逐条 LLM 打分是"伪嵌入"高成本路径（见 docs/RiffCode项目实现细节梳理.md §11 B3），
向量检索留 P1 pgvector。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy import delete, or_, select, update

from app.agent.experience.base import BaseExperienceStore, Experience

logger = logging.getLogger(__name__)


class PgExperienceStore(BaseExperienceStore):
    """PG 子串/关键词经验存储。无任何 LLM 调用。"""

    def __init__(self, session_factory: Any | None = None):
        # session_factory 传 None 时惰性取 AsyncSessionLocal（对齐
        # task_persistence/session_cleanup 的惰性导入惯例，防循环导入）
        self._session_factory = session_factory

    def _factory(self):
        if self._session_factory is not None:
            return self._session_factory
        from app.db.session import AsyncSessionLocal

        return AsyncSessionLocal

    # ---------- 写 ----------

    async def save(self, experience: Experience) -> str:
        from app.models.experience import ExperienceModel

        async with self._factory()() as session:
            row = ExperienceModel(
                id=experience.id,
                task=experience.task[:500],
                task_type=(experience.task_type or "general")[:50],
                description=experience.description or "",
                solution=experience.solution or "",
                steps=experience.steps or [],
                success=bool(experience.success),
                success_count=experience.success_count,
                failure_count=0,
                meta_data=experience.metadata or {},
            )
            session.add(row)
            await session.commit()
        return experience.id

    async def increment_success(self, exp_id: str) -> None:
        from app.models.experience import ExperienceModel

        async with self._factory()() as session:
            await session.execute(
                update(ExperienceModel)
                .where(ExperienceModel.id == exp_id)
                .values(success_count=ExperienceModel.success_count + 1)
            )
            await session.commit()

    async def delete(self, exp_id: str) -> bool:
        from app.models.experience import ExperienceModel

        async with self._factory()() as session:
            result = await session.execute(
                delete(ExperienceModel).where(ExperienceModel.id == exp_id)
            )
            await session.commit()
            return bool(getattr(result, "rowcount", 0))

    # ---------- 读 ----------

    async def get(self, exp_id: str) -> Experience | None:
        from app.models.experience import ExperienceModel

        async with self._factory()() as session:
            row = (
                await session.execute(
                    select(ExperienceModel).where(ExperienceModel.id == exp_id)
                )
            ).scalars().first()
        return self._to_experience(row) if row else None

    async def search(
        self,
        query: str,
        task_type: str | None = None,
        top_k: int = 5,
    ) -> list[Experience]:
        """子串/关键词检索：空白分词后逐词 ILIKE（OR），无 LLM 打分。

        空查询 = 取全表（按 success_count 降序），供上层兜底列举。
        """
        from app.models.experience import ExperienceModel

        terms = [t for t in (query or "").split() if t] or ([query] if query else [])
        stmt = select(ExperienceModel)
        if task_type:
            stmt = stmt.where(ExperienceModel.task_type == task_type)
        if terms:
            like = [
                or_(
                    ExperienceModel.task.ilike(f"%{t}%"),
                    ExperienceModel.description.ilike(f"%{t}%"),
                    ExperienceModel.solution.ilike(f"%{t}%"),
                )
                for t in terms
            ]
            stmt = stmt.where(or_(*like))
        stmt = stmt.order_by(
            ExperienceModel.success_count.desc(), ExperienceModel.created_at.desc()
        ).limit(top_k)

        async with self._factory()() as session:
            rows = (await session.execute(stmt)).scalars().all()
        return [self._to_experience(r) for r in rows]

    async def find_by_task(self, task: str) -> list[Experience]:
        """等值查重（同 task 精确命中），幂等写入用。"""
        from app.models.experience import ExperienceModel

        async with self._factory()() as session:
            rows = (
                await session.execute(
                    select(ExperienceModel).where(ExperienceModel.task == task)
                )
            ).scalars().all()
        return [self._to_experience(r) for r in rows]

    # ---------- 映射 ----------

    @staticmethod
    def _to_experience(row: Any) -> Experience:
        created = getattr(row, "created_at", None) or datetime.now()
        return Experience(
            id=str(getattr(row, "id", "")),
            task=row.task,
            task_type=row.task_type,
            description=row.description or "",
            solution=row.solution or "",
            steps=getattr(row, "steps", None) or [],
            success=bool(getattr(row, "success", True)),
            created_at=created,
            success_count=int(getattr(row, "success_count", 1) or 1),
            metadata=getattr(row, "meta_data", None) or {},
        )
