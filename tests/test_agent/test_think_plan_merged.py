"""阶段二：think+plan 合并为单次 LLM 调用（2026-12-09，生产 57 步任务取证）。

旧缺陷（session_1795066602864 取证）：每轮 think→plan 两次独立 LLM 调用，
共享同一份上下文、think 全文还被 plan 再读一遍——45 次调用中 think/plan 各 16。
新契约：
1. plan_action_with_feedback 一次调用同时产出思考与动作：prompt 复用
   THOUGHT_PROMPT（规则1-14 行为载体，test_thought_rules 回归），
   剥掉其收尾指令"请输出你的思考："，输出格式新增"思考:"行（五行）；
2. _parse_planning_response 抽取"思考:"行并从文本剥除，
   防思考正文里的"动作:"字样污染动作正则；
3. LLM 失败降级路径不变（general_response）。
用例只增不减：本文件全部为新增。
"""

import asyncio
from types import SimpleNamespace

from app.agent.graphs.nodes.planner import Planner

RESPONSE = (
    "思考: 上一步读取失败，本轮改用绝对路径并直接写入测试文件。\n"
    "动作: file_operations\n"
    '参数: {"operation": "write", "path": "tests/test_demo.py", '
    '"content": "def test_demo():\\n    assert True"}\n'
    "原因: 创建测试文件是本待办的承诺产出\n"
    "目标文件: tests/test_demo.py\n"
)

RESPONSE_NO_THOUGHT = (
    "动作: read_file\n"
    '参数: {"path": "app/main.py"}\n'
    "原因: 先看现状\n"
    "目标文件: 无\n"
)


def _run(coro):
    return asyncio.run(coro)


def test_parse_extracts_thought_and_keeps_fields():
    p = Planner()
    r = p._parse_planning_response(RESPONSE, {"id": 1, "title": "t"})
    assert r["thought"].startswith("上一步读取失败")
    assert r["action"] == "file_operations"
    assert r["params"]["operation"] == "write"
    assert "test_demo" in r["params"]["content"]
    assert r["reason"].startswith("创建测试文件")
    assert r["target_files"] == ["tests/test_demo.py"]


def test_parse_legacy_four_line_no_thought_key():
    """旧四行响应不新增 thought 键，兼容既有解析断言。"""
    p = Planner()
    r = p._parse_planning_response(RESPONSE_NO_THOUGHT, {"id": 1, "title": "t"})
    assert "thought" not in r
    assert r["action"] == "read_file"
    assert r["params"]["path"] == "app/main.py"


def test_parse_thought_containing_action_colon_does_not_pollute():
    """思考正文里出现"动作:"（含冒号）时，剥除后不污染动作正则。"""
    resp = (
        "思考: 下一步动作: read_file 只是举例，实际要写文件。\n"
        "动作: file_operations\n"
        '参数: {"operation": "write", "path": "a.py", "content": "x=1"}\n'
        "原因: 写文件\n"
        "目标文件: a.py\n"
    )
    p = Planner()
    r = p._parse_planning_response(resp, {"id": 1, "title": "t"})
    assert r["thought"].startswith("下一步动作: read_file 只是举例")
    assert r["action"] == "file_operations"
    assert r["params"]["operation"] == "write"


def test_merged_single_llm_call_with_full_prompt(monkeypatch):
    """合并后：一次 LLM 调用同时产出思考与动作，prompt 含规则/上下文/反馈。"""
    captured = {}

    async def fake_llm(self, messages, **kw):
        captured["prompt"] = messages[0]["content"]
        captured["max_tokens"] = kw.get("max_tokens")
        return SimpleNamespace(content=RESPONSE)

    monkeypatch.setattr(Planner, "_llm_chat", fake_llm, raising=True)
    p = Planner()
    res = _run(p.plan_action_with_feedback(
        task="给项目补测试",
        todo={"id": 3, "title": "写测试"},
        thought_context="【多轮历史】CTX_MARK_MARKER",
        last_error="ModuleNotFoundError: No module named 'app'",
        last_error_code="EXEC_FAILED",
    ))

    # 一次调用同时产出思考与动作
    assert res["thought"].startswith("上一步读取失败")
    assert res["action"] == "file_operations"

    prompt = captured["prompt"]
    # THOUGHT_PROMPT 规则1-14 保留（行为载体）
    assert "不主动新建仓库/CI 基建" in prompt
    # 思考上下文进 prompt
    assert "CTX_MARK_MARKER" in prompt
    # 失败反馈进 prompt（原文 + 结构化错误码）
    assert "ModuleNotFoundError" in prompt
    assert "EXEC_FAILED" in prompt
    # 收尾指令被剥掉、无"## 你的思考"输入段
    assert "请输出你的思考：" not in prompt
    assert "## 你的思考" not in prompt
    # 输出格式含思考行
    assert "思考: <≤150字" in prompt
    # 输出 token 留量（4096+思考行）
    assert captured["max_tokens"] == 4608


def test_merged_llm_failure_falls_back(monkeypatch):
    """LLM 失败走既有降级路径，不抛异常。"""
    async def boom(self, **kw):
        raise RuntimeError("no network")

    monkeypatch.setattr(Planner, "_llm_chat", boom, raising=True)
    p = Planner()
    res = _run(p.plan_action_with_feedback(
        task="t", todo={"id": 1, "title": "x"}, thought_context="",
    ))
    assert res["action"] == "general_response"
