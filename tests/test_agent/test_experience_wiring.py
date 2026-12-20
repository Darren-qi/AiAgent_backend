"""B3-P0 经验库接线测试（docs/plans/2026-12-19-不完善项修复计划.md Task 15）。

覆盖：
1. 写→查→命中：任务成功收尾落经验 → planner `_retrieve_similar_experiences` 检索到
2. 幂等去重：同 task / 同摘要不重复写，只加 success_count
3. 降级路径：检索/写入失败不阻塞规划与收尾（planner 返回 None、recorder 不抛）
4. PG 检索走子串/关键词（ILIKE），**禁 LLM 逐条打分**（用户铁律）
"""

from __future__ import annotations

import pytest

from app.agent.experience.base import Experience
from app.agent.experience.saver import MemoryExperienceStore


def _boom(*_args, **_kwargs):
    raise RuntimeError("store exploded")


@pytest.fixture
def mem_store(monkeypatch):
    """内存经验 store，注入 store_factory（planner/recorder 都从工厂取）。"""
    store = MemoryExperienceStore()
    monkeypatch.setattr(
        "app.agent.experience.store_factory.get_experience_store",
        lambda: store,
    )
    return store


class TestWriteReadHit:
    """写→查→命中。"""

    @pytest.mark.asyncio
    async def test_save_then_planner_retrieves(self, mem_store):
        from app.agent.experience.recorder import record_task_experience
        from app.agent.graphs.nodes.planner import Planner

        exp_id = await record_task_experience(
            task="爬取新闻网站标题",
            task_type="crawler",
            solution="用 requests 抓取列表页并解析 h2 标题",
            steps=[{"action": "search", "description": "定位列表页"}],
        )
        assert exp_id is not None

        hit = await Planner()._retrieve_similar_experiences("爬取新闻网站标题")
        assert hit is not None
        assert "requests" in hit

    @pytest.mark.asyncio
    async def test_no_experience_returns_none(self, mem_store):
        from app.agent.graphs.nodes.planner import Planner

        assert await Planner()._retrieve_similar_experiences("无经验任务XYZ") is None


class TestIdempotentSave:
    """幂等去重：同 task/同摘要不重复写。"""

    @pytest.mark.asyncio
    async def test_same_task_not_duplicated(self, mem_store):
        from app.agent.experience.recorder import record_task_experience

        kw = dict(task="爬取新闻网站标题", task_type="crawler", solution="requests 抓取")
        first = await record_task_experience(**kw)
        second = await record_task_experience(**kw)

        assert first is not None and second == first
        assert mem_store.count() == 1
        assert mem_store.get_all()[0].success_count == 2

    @pytest.mark.asyncio
    async def test_same_summary_not_duplicated(self, mem_store):
        """同摘要（description）不同 task 也不重复写。"""
        from app.agent.experience.recorder import record_task_experience

        await record_task_experience(
            task="任务A", task_type="general",
            description="摘要相同", solution="同一套做法",
        )
        await record_task_experience(
            task="任务B", task_type="general",
            description="摘要相同", solution="同一套做法",
        )
        assert mem_store.count() == 1

    @pytest.mark.asyncio
    async def test_different_task_writes_separate_rows(self, mem_store):
        from app.agent.experience.recorder import record_task_experience

        await record_task_experience(task="任务A", description="A 的摘要", solution="做法A")
        await record_task_experience(task="任务B", description="B 的摘要", solution="做法B")
        assert mem_store.count() == 2


class TestDegradePaths:
    """失败降级：绝不阻塞规划主链与收尾。"""

    @pytest.mark.asyncio
    async def test_retrieve_degrades_when_search_raises(self, mem_store, monkeypatch):
        from app.agent.graphs.nodes.planner import Planner

        monkeypatch.setattr(mem_store, "search", _boom)
        assert await Planner()._retrieve_similar_experiences("任意任务") is None

    @pytest.mark.asyncio
    async def test_retrieve_degrades_when_store_factory_raises(self, monkeypatch):
        from app.agent.graphs.nodes.planner import Planner

        monkeypatch.setattr(
            "app.agent.experience.store_factory.get_experience_store", _boom
        )
        assert await Planner()._retrieve_similar_experiences("任意任务") is None

    @pytest.mark.asyncio
    async def test_record_swallows_store_errors(self, mem_store, monkeypatch):
        from app.agent.experience.recorder import record_task_experience

        monkeypatch.setattr(mem_store, "save", _boom)
        assert await record_task_experience(task="任务X", solution="s") is None


class TestNoLlmScoring:
    """禁 LLM 打分：检索/落库链路任何 LLM 调用都应触发测试失败。"""

    @pytest.mark.asyncio
    async def test_retrieve_hits_without_any_llm_call(self, mem_store, monkeypatch):
        from app.agent.experience.recorder import record_task_experience
        from app.agent.graphs.nodes.planner import Planner
        from app.agent.llm.factory import LLMFactory

        monkeypatch.setattr(LLMFactory, "chat", _boom)

        await record_task_experience(
            task="爬取新闻网站标题", task_type="crawler", solution="requests 抓取"
        )
        hit = await Planner()._retrieve_similar_experiences("爬取新闻网站标题")
        assert hit is not None and "requests" in hit


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        rows = self._rows

        class _Sc:
            def all(self_inner):
                return rows

        return _Sc()


class _FakeSession:
    """记录语句的假 AsyncSession（对齐 tests/test_agent/test_task_persistence.py 惯例）。"""

    def __init__(self, rows, rec):
        self._rows = rows
        self.rec = rec

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, stmt):
        self.rec.append(stmt)
        return _FakeResult(self._rows)

    async def commit(self):
        self.rec.append("commit")

    async def refresh(self, _obj):
        return None

    def add(self, obj):
        self.rec.append(obj)


def _fake_factory(rows, rec):
    def factory():
        return _FakeSession(rows, rec)

    return factory


class TestPgStoreKeywordSearch:
    """PgExperienceStore：子串/关键词（ILIKE）检索 + find_by_task 精确查重。"""

    def _row(self):
        from app.models.experience import ExperienceModel

        return ExperienceModel(
            task="爬取新闻网站标题",
            task_type="crawler",
            description="抓列表页解析标题",
            solution="requests + BeautifulSoup",
            success=True,
            success_count=3,
        )

    @pytest.mark.asyncio
    async def test_search_uses_ilike_and_maps_rows(self, monkeypatch):
        from sqlalchemy.dialects import postgresql

        from app.agent.experience.pg_store import PgExperienceStore
        from app.agent.llm.factory import LLMFactory

        monkeypatch.setattr(LLMFactory, "chat", _boom)  # 禁 LLM：调用即测试失败
        rec: list = []
        store = PgExperienceStore(session_factory=_fake_factory([self._row()], rec))

        results = await store.search(query="新闻 标题", top_k=5)

        assert len(results) == 1
        exp = results[0]
        assert isinstance(exp, Experience)
        assert exp.success_count == 3
        sql = str(
            rec[0].compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        assert "ILIKE" in sql.upper()
        assert "新闻" in sql

    @pytest.mark.asyncio
    async def test_find_by_task_is_exact_match(self):
        from sqlalchemy.dialects import postgresql

        from app.agent.experience.pg_store import PgExperienceStore

        rec: list = []
        store = PgExperienceStore(session_factory=_fake_factory([self._row()], rec))

        found = await store.find_by_task("爬取新闻网站标题")
        assert [e.task for e in found] == ["爬取新闻网站标题"]
        sql = str(rec[0].compile(dialect=postgresql.dialect()))
        assert "ILIKE" not in sql.upper()  # 精确等值查重，非模糊
