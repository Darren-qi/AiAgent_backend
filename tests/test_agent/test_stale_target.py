"""同目标连击停滞提示（Task 17，2026-12-20；TC-S16-32 配套）。

背景：评测回放实测「write 重复 10+ 次内容反复重写」在既有防线下全部漏过——
duplicate_call 比 params 全等（content 变即不中）、LoopDetector exact_loop
比 plan 措辞（LLM 每轮措辞变即不中）、no_progress 比 result 内容（结果略变
即不中）。渐进式空转对四道结构化防线全盲。

补位（零 LLM 成本、结构化字段读取非语义判断，不违"判断用 LLM"铁律）：
- main_graph `_tool_target_key(action, params)`：path / files[].path /
  全 params fallback 的确定性 key，同目标连击计数
- 计数 ≥3 轮传 planner `stale_rounds`，注入原则性停滞提示（只提醒不中断，
  合法分块写同 path 不会被拦）
"""

import asyncio

from app.agent.graphs.main_graph import _tool_target_key
from app.agent.graphs.nodes.planner import Planner
from types import SimpleNamespace

RESPONSE = (
    "思考: 上一轮已写入同名文件，本轮换方式核对。\n"
    "动作: file_operations\n"
    '参数: {"operation": "write", "path": "app.py", "content": "x=1"}\n'
    "原因: 重写\n"
)


def _run(coro):
    return asyncio.run(coro)


# ---------- _tool_target_key：结构化目标 key ----------

def test_same_path_different_content_same_key():
    """同 path 不同 content → key 相同（这正是渐进式空转的形态）。"""
    k1 = _tool_target_key("file_operations", {"operation": "write", "path": "a.py", "content": "v1"})
    k2 = _tool_target_key("file_operations", {"operation": "write", "path": "a.py", "content": "v2"})
    assert k1 == k2, "同 path 不同 content 必须判同目标（否则连击计数失效）"


def test_different_path_different_key():
    k1 = _tool_target_key("file_operations", {"operation": "write", "path": "a.py", "content": "x"})
    k2 = _tool_target_key("file_operations", {"operation": "write", "path": "b.py", "content": "x"})
    assert k1 != k2, "写不同文件是实质进展，不得判同目标（防误伤批量多文件任务）"


def test_files_batch_order_insensitive():
    """files 批量 key 与数组顺序无关（同一批文件不同排列=同目标）。"""
    k1 = _tool_target_key("file_operations", {"operation": "write", "files": [
        {"path": "a.py", "content": "1"}, {"path": "b.py", "content": "2"}]})
    k2 = _tool_target_key("file_operations", {"operation": "write", "files": [
        {"path": "b.py", "content": "9"}, {"path": "a.py", "content": "8"}]})
    assert k1 == k2


def test_files_batch_different_set_different_key():
    k1 = _tool_target_key("file_operations", {"files": [{"path": "a.py"}]})
    k2 = _tool_target_key("file_operations", {"files": [{"path": "c.py"}]})
    assert k1 != k2


def test_no_path_falls_back_to_full_params():
    """无 path 的动作（如 sandbox code）→ 全 params 序列化，语义等同全等比对。"""
    k1 = _tool_target_key("sandbox", {"code": "print(1)"})
    k2 = _tool_target_key("sandbox", {"code": "print(2)"})
    k3 = _tool_target_key("sandbox", {"code": "print(1)"})
    assert k1 != k2 and k1 == k3


def test_non_dict_params_does_not_crash():
    k = _tool_target_key("general_response", "just text")
    assert isinstance(k, tuple)


# ---------- planner 停滞提示注入 ----------

def _plan_with(stale_rounds: int) -> str:
    captured = {}

    async def fake_llm(self, messages, **kw):
        captured["prompt"] = messages[0]["content"]
        return SimpleNamespace(content=RESPONSE)

    orig = Planner._llm_chat
    Planner._llm_chat = fake_llm
    try:
        p = Planner()
        _run(p.plan_action_with_feedback(
            task="写文件",
            todo={"id": 1, "title": "写入"},
            thought_context="CTX",
            stale_rounds=stale_rounds,
        ))
    finally:
        Planner._llm_chat = orig
    return captured["prompt"]


def test_stale_prompt_injected_at_three():
    """连击 ≥3 → 注入停滞提示（含轮数与原则性指令）。"""
    prompt = _plan_with(3)
    assert "进度停滞提示" in prompt, "stale_rounds=3 必须注入停滞提示"
    assert "连续 3 轮" in prompt
    assert "核对任务要求" in prompt


def test_stale_prompt_absent_below_three():
    """<3 轮不注入（边界：2 不注入、0 不注入）——防打扰正常推进。"""
    assert "进度停滞提示" not in _plan_with(2)
    assert "进度停滞提示" not in _plan_with(0)


def test_stale_prompt_present_alongside_error_feedback():
    """停滞与错误反馈可共存（失败重试场景两者同时出现）。"""
    captured = {}

    async def fake_llm(self, messages, **kw):
        captured["prompt"] = messages[0]["content"]
        return SimpleNamespace(content=RESPONSE)

    orig = Planner._llm_chat
    Planner._llm_chat = fake_llm
    try:
        p = Planner()
        _run(p.plan_action_with_feedback(
            task="写文件",
            todo={"id": 1, "title": "写入"},
            thought_context="CTX",
            last_error="缺少 path 参数",
            last_error_code="MISSING_PARAM",
            stale_rounds=4,
        ))
    finally:
        Planner._llm_chat = orig
    prompt = captured["prompt"]
    assert "缺少 path 参数" in prompt and "进度停滞提示" in prompt
