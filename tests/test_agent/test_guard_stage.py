"""ToolGuard stage 校验关卡（B2 第 0.5 关，2026-12-19）。

语义：stage="plan"（规划期）只允许规划期可用集——skill.stage∈{plan,both}
且 risk=read（与 filter_skills_by_policy(stage="plan") 同口径）。规划期提名
执行期专属技能（stage=execute，如 sandbox）或非只读技能（write/exec/network）
→ 结构化拒绝 STAGE_DENIED；execute 期（默认）一切照旧。

背景：当前活规划路径 create_quick_todos 不注入技能清单、不经 ToolGuard，
无规划期执行路径——本关卡为防御未来接线（详见
docs/plans/2026-12-19-不完善项修复计划.md Task 5 完成证据）。
"""

import pytest

from app.agent.skills.core.progressive_loader import get_loader
from app.agent.skills.guard import tool_guard
from app.core.config import get_settings


@pytest.fixture(autouse=True)
def _clean_guard(monkeypatch):
    """单例状态隔离（与 test_tool_guard 同约定）。"""
    tool_guard.reset()
    monkeypatch.setattr(get_settings(), "tool_approval_mode", "auto")
    yield
    tool_guard.reset()


# ---------- 规划期（stage="plan"）：提名执行期技能 → 结构化拒绝 ----------

def test_plan_stage_rejects_execute_only_skill():
    """规划期提名 stage=execute 技能（sandbox）→ STAGE_DENIED。"""
    d = tool_guard.begin("sandbox", {"code": "print(1)"}, stage="plan")
    assert d is not None, "规划期不得放行执行期专属技能 sandbox"
    assert d["denied"] is True
    assert d["error_code"] == "STAGE_DENIED"
    assert "规划期" in d["message"]


def test_plan_stage_rejects_write_skill():
    """规划期提名 write 风险技能（file_operations）→ 结构化拒绝。"""
    d = tool_guard.begin(
        "file_operations",
        {"operation": "write", "path": "a.py", "content": "x"},
        stage="plan",
    )
    assert d is not None
    assert d["denied"] is True
    assert d["error_code"] == "STAGE_DENIED"


def test_plan_stage_rejects_network_skill():
    """规划期提名 network 风险技能（search）→ 拒（plan 只读集同口径）。"""
    d = tool_guard.begin("search", {"query": "x"}, stage="plan")
    assert d is not None
    assert d["error_code"] == "STAGE_DENIED"


def test_plan_stage_allows_read_skill():
    """规划期提名 read 技能（search_files，stage=both）→ 放行。"""
    assert tool_guard.begin(
        "search_files", {"pattern": "foo"}, stage="plan") is None


# ---------- execute 期：一切照旧 ----------

def test_execute_stage_sandbox_allowed():
    """execute 期 sandbox 照旧放行（显式 stage 与默认值两种形态）。"""
    assert tool_guard.begin("sandbox", {"code": "print(1)"}, stage="execute") is None
    assert tool_guard.begin("sandbox", {"code": "print(1)"}) is None


def test_execute_stage_write_allowed():
    """execute 期 write 技能照旧放行（审批 auto 模式不受 stage 关卡影响）。"""
    assert tool_guard.begin(
        "file_operations",
        {"operation": "write", "path": "a.py", "content": "x"},
        stage="execute",
    ) is None


# ---------- loader.execute 透传 ----------

async def test_loader_execute_passes_stage_plan(monkeypatch):
    """loader.execute(stage="plan") 透传给 begin：sandbox 被拒且不进执行。"""
    loader = get_loader()

    async def _boom(**kw):  # pragma: no cover - 到这里就是失败
        raise AssertionError("守卫拒绝后不得进入 skill 执行")

    monkeypatch.setitem(loader._executors, "sandbox", _boom)
    r = await loader.execute("sandbox", {"code": "print(1)"}, stage="plan")
    assert r.success is False
    assert r.error_code == "STAGE_DENIED"


async def test_loader_execute_default_stage_backward_compat(monkeypatch):
    """不传 stage = execute 期语义，行为与改动前一致。"""
    loader = get_loader()
    calls = {"n": 0}

    async def fake(**kw):
        calls["n"] += 1
        from app.agent.skills.core.base_skill import SkillResult
        return SkillResult(success=True, data={"stdout": "ok"})

    monkeypatch.setitem(loader._executors, "sandbox", fake)
    r = await loader.execute("sandbox", {"code": "print(1)"})
    assert r.success is True, r.error
    assert calls["n"] == 1
