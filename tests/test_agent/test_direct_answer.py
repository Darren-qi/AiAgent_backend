"""简单问答直答路由（2026-12-11 用户需求，用户四问之 1）。

用户要求：简单问答直接用大模型能力输出答案——不任务拆解、不迭代执行、
不生成文件；复杂任务才走 Thought-Planning-执行循环。

路由契约（AgentGraph.execute 步骤 6.0 + Planner）：
1. QUICK_TODOS_PROMPT 让规划 LLM 初判 [CHAT]（纯文字问答）→ 单条待办带
   chat=True；解析层 _parse_quick_todos 识别标记；
2. 单条 chat 待办且任务文本未点名文件（_seed_files_from_task_text）→
   一次 Planner.direct_answer 直接作答，不进 _execute_unified；
3. 任务点名了文件 / 直答失败（LLM 报错）→ 降级统一引擎，不中断任务；
4. 收尾顺序铁律：落库（断点清理/任务完成）先于 complete 事件
   （2026-11-14 TC-S16-03：前端收到 complete 即断开，后置操作被取消打断）。

用例只增不减：本文件全部为新增。
"""

import pytest

from app.agent.graphs.main_graph import AgentGraph
from app.agent.graphs.nodes.planner import Planner, QUICK_TODOS_PROMPT


class _UnifiedCalled(BaseException):
    """哨兵：统一执行引擎被调用（直答路由测试反用）。

    继承 BaseException 而非 Exception——execute() 外层有 except Exception
    兜底转成错误响应，用 Exception 会让哨兵被吞掉、测不出路由。
    """


CHAT_TODO = [{
    "id": 1, "title": "直接回答：什么是递归", "action": None,
    "params": {}, "status": "pending", "simple": True, "chat": True,
}]


def _patch_routing(monkeypatch, graph, *, todos, answer="递归是一种……"):
    """把执行前 preamble（安全/意图/状态库/LLM 规划）全部打桩，只留路由真逻辑。"""
    async def _safety(state):
        return state

    async def _intent(state):
        state.intent = "general"
        state.confidence = 0.9
        return state

    async def _boom(state, exec_context, on_step=None):
        raise _UnifiedCalled()

    async def _quick(task):
        return [dict(t) for t in todos]

    async def _answer(**kwargs):
        return answer

    monkeypatch.setattr(graph, "_safety_check", _safety)
    monkeypatch.setattr(graph, "_detect_intent", _intent)
    monkeypatch.setattr(graph, "_ensure_state_manager", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_execute_unified", _boom)
    monkeypatch.setattr(graph._planner, "create_quick_todos", _quick)
    monkeypatch.setattr(graph._planner, "direct_answer", _answer)


@pytest.mark.asyncio
async def test_chat_todo_routes_to_direct_answer(monkeypatch):
    """[CHAT] 待办 + 任务未点名文件 → 直答，不进统一引擎"""
    graph = AgentGraph()
    _patch_routing(monkeypatch, graph, todos=CHAT_TODO)
    events = []

    result = await graph.execute(
        task="什么是递归？",
        context={"history_note": "用户上轮问了二分查找"},
        session_id="test_direct_answer",
        on_step=lambda t, d: events.append((t, d)),
    )

    assert result["success"] is True
    assert result["result"] == "递归是一种……"
    kinds = [t for t, _ in events]
    assert "todos" in kinds
    assert "todo_complete" in kinds
    assert "final_summary" in kinds
    assert "complete" in kinds
    # 直答不产生过程步骤（不拆步骤、不执行工具）
    assert "action" not in kinds
    assert "observation" not in kinds
    assert "thought" not in kinds


@pytest.mark.asyncio
async def test_direct_answer_receives_task_and_history(monkeypatch):
    """直答调用必须带上原任务与历史上下文（多轮问答依赖）"""
    graph = AgentGraph()
    seen = {}

    async def _safety(state):
        return state

    async def _intent(state):
        state.intent = "general"
        return state

    async def _quick(task):
        return [dict(t) for t in CHAT_TODO]

    async def _answer(**kwargs):
        seen.update(kwargs)
        return "答"

    async def _boom(*a, **k):
        raise _UnifiedCalled()

    monkeypatch.setattr(graph, "_safety_check", _safety)
    monkeypatch.setattr(graph, "_detect_intent", _intent)
    monkeypatch.setattr(graph, "_ensure_state_manager", lambda *a, **k: None)
    monkeypatch.setattr(graph, "_execute_unified", _boom)
    monkeypatch.setattr(graph._planner, "create_quick_todos", _quick)
    monkeypatch.setattr(graph._planner, "direct_answer", _answer)

    await graph.execute(
        task="什么是递归？",
        context={"history_note": "历史A"},
        session_id="test_direct_answer2",
    )
    assert seen["task"] == "什么是递归？"
    assert seen["history_note"] == "历史A"


@pytest.mark.asyncio
async def test_task_naming_file_skips_direct(monkeypatch):
    """任务点名了文件（如 report.md）→ 即使被初判 [CHAT] 也走统一引擎（要产文件）"""
    graph = AgentGraph()
    _patch_routing(monkeypatch, graph, todos=CHAT_TODO)
    called = {"direct": 0}

    async def _answer(**kwargs):
        called["direct"] += 1
        return "不应直答"

    monkeypatch.setattr(graph._planner, "direct_answer", _answer)

    with pytest.raises(_UnifiedCalled):
        await graph.execute(
            task="什么是递归？写进 report.md",
            session_id="test_direct_answer_file",
        )
    assert called["direct"] == 0


@pytest.mark.asyncio
async def test_direct_answer_failure_falls_back_to_unified(monkeypatch):
    """直答 LLM 报错 → 降级统一引擎，不中断任务"""
    graph = AgentGraph()
    _patch_routing(monkeypatch, graph, todos=CHAT_TODO)

    async def _fail(**kwargs):
        raise RuntimeError("api down")

    monkeypatch.setattr(graph._planner, "direct_answer", _fail)

    with pytest.raises(_UnifiedCalled):
        await graph.execute(
            task="什么是递归？",
            session_id="test_direct_answer_fallback",
        )


@pytest.mark.asyncio
async def test_non_chat_todo_goes_unified(monkeypatch):
    """普通（非 chat）待办不触发直答——复杂任务仍走任务拆解/迭代"""
    graph = AgentGraph()
    normal = [{"id": 1, "title": "创建 JWT 认证工具类", "action": None,
               "params": {}, "status": "pending"}]
    _patch_routing(monkeypatch, graph, todos=normal)
    called = {"direct": 0}

    async def _answer(**kwargs):
        called["direct"] += 1
        return "不应直答"

    monkeypatch.setattr(graph._planner, "direct_answer", _answer)

    with pytest.raises(_UnifiedCalled):
        await graph.execute(
            task="为用户模块添加 JWT 认证功能",
            session_id="test_direct_answer_normal",
        )
    assert called["direct"] == 0


class TestChatParsing:
    """[CHAT] 标记解析（Planner._parse_quick_todos）"""

    def test_chat_marker(self):
        todos = Planner()._parse_quick_todos(
            "- [ ] 直接回答：什么是递归 [CHAT]")
        assert len(todos) == 1
        assert todos[0]["chat"] is True
        assert todos[0]["simple"] is True
        assert "[CHAT]" not in todos[0]["title"]
        assert todos[0]["action"] is None  # 无动作 = 不会触发工具执行

    def test_simple_marker_unchanged(self):
        todos = Planner()._parse_quick_todos(
            "- [ ] 在 main.py 中添加日志打印 [SIMPLE]")
        assert todos[0].get("simple") is True
        assert not todos[0].get("chat")

    def test_multi_todos_unchanged(self):
        todos = Planner()._parse_quick_todos(
            "- [ ] 创建A\n- [ ] 实现B\n- [ ] 验证C")
        assert len(todos) == 3
        assert not any(t.get("chat") for t in todos)

    def test_prompt_documents_chat(self):
        """提示词必须写明 [CHAT] 规则与示例（否则模型不会输出该标记）"""
        p = QUICK_TODOS_PROMPT.format(task="什么是递归？")
        assert "[CHAT]" in p
        assert "不需要调用任何工具" in p or "不需要产出任何文件" in p
