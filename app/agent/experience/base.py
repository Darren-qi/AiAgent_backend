"""
经验基类模块
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass
class Experience:
    """经验条目"""
    id: str
    task: str
    task_type: str
    description: str
    solution: str
    steps: list[dict[str, Any]]
    success: bool
    created_at: datetime
    success_count: int = 1
    metadata: dict[str, Any] | None = None


class BaseExperienceStore(ABC):
    """经验存储基类"""

    @abstractmethod
    async def save(self, experience: Experience) -> str:
        """保存经验"""
        pass

    @abstractmethod
    async def get(self, exp_id: str) -> Experience | None:
        """获取经验"""
        pass

    @abstractmethod
    async def search(
        self,
        query: str,
        task_type: str | None = None,
        top_k: int = 5
    ) -> list[Experience]:
        """搜索经验"""
        pass

    @abstractmethod
    async def delete(self, exp_id: str) -> bool:
        """删除经验"""
        pass

    @abstractmethod
    async def increment_success(self, exp_id: str) -> None:
        """增加成功次数"""
        pass

    async def find_by_task(self, task: str) -> list[Experience]:
        """按任务原文/摘要精确查重（写入方幂等去重用）。

        默认走 search 兜底后精确匹配（同 task 或同摘要命中）；
        DB 实现应覆写为等值查询。失败返回空列表（查重失败宁可放过也不抛）。
        """
        try:
            candidates = await self.search(query=task, top_k=20)
        except Exception:
            return []
        return [
            exp
            for exp in candidates
            if exp.task == task or (exp.description or "") == task
        ]
