"""经验存储工厂（B3-P0）

默认返回 PG 存储（子串/关键词检索，禁 LLM 打分）；
初始化失败降级 MemoryExperienceStore（内存），绝不让经验库故障影响主链。
测试可 monkeypatch `get_experience_store` 注入假 store。
"""

from __future__ import annotations

import logging

from app.agent.experience.base import BaseExperienceStore

logger = logging.getLogger(__name__)

_store: BaseExperienceStore | None = None


def get_experience_store() -> BaseExperienceStore:
    """获取经验存储单例（PG 优先，失败降级内存）。"""
    global _store
    if _store is None:
        try:
            from app.agent.experience.pg_store import PgExperienceStore

            _store = PgExperienceStore()
        except Exception as e:  # pragma: no cover - 极端环境兜底
            logger.warning(f"[ExperienceStore] PG 存储不可用，降级内存: {e}")
            from app.agent.experience.saver import MemoryExperienceStore

            _store = MemoryExperienceStore()
    return _store
