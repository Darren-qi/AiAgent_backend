"""P0 双修（2026-11-25 生产 session_1795066602864 19:44 复盘）。

事故：14 轮里约 5 轮零产出，预算烧尽判失败——
1. duplicate_read 守卫断粮：守卫前提"内容仍在上下文"被 ContextManager
   折叠/掩码打破，模型原话"我实际上并没有看到 test_main.py 的完整内容"
   却被禁读，只能赌猜 URL；
2. sandbox exit_1 丢 stdout：pytest 失败摘要"3 failed, 8 passed"全在
   stdout，error 只拼 stderr（只有 deprecation warning），观察快路径
   把"用例跑挂"误报成"工具故障: 调整参数重试"，模型白烧轮次。

修复：
1. 跳过重复读时从磁盘回注文件当前内容（data.content，与正常 read 同通道）；
2. error 拼 stdout 尾部 + observe 对 exit_N 走"程序已执行"反馈（非参数故障）。
"""

import asyncio
from pathlib import Path

from app.agent.graphs.main_graph import _read_files_snapshot
from app.agent.graphs.nodes.planner import Planner
from app.agent.skills.sandbox.skill import skill as sandbox_skill

# ---------- P0-1: 磁盘快照回注 ----------

class TestReadFilesSnapshot:

    def test_snapshot_returns_content(self, tmp_path: Path, monkeypatch):
        """快照从 task_path 下读出文件内容。"""
        import app.agent.skills.file_operations.skill as fo
        monkeypatch.setattr(fo, "get_tasks_dir", lambda: tmp_path)
        (tmp_path / "t1").mkdir()
        (tmp_path / "t1" / "routes.py").write_text(
            "@bp.route('/x')\ndef index(): ...", encoding="utf-8")
        out = _read_files_snapshot(["routes.py"], "t1")
        assert "bp.route('/x')" in out
        assert "=== routes.py ===" in out

    def test_snapshot_missing_file_returns_empty(self, tmp_path: Path, monkeypatch):
        """文件不存在 → 空串（调用方降级为旧文案，不抛异常）。"""
        import app.agent.skills.file_operations.skill as fo
        monkeypatch.setattr(fo, "get_tasks_dir", lambda: tmp_path)
        assert _read_files_snapshot(["ghost.py"], "t_none") == ""

    def test_snapshot_keeps_dotfile_paths(self, tmp_path: Path, monkeypatch):
        """dotfile 路径必须能回注（生产 2026-11-26 session_1795066602864：
        旧 lstrip("./") 按字符集剥离，把 .github 的开头点剥掉 → 回注空串 →
        误报"文件可能已移动/删除" → 模型被引导去 search_files 又撞
        "路径是文件不是目录"，白烧两轮）。"""
        import app.agent.skills.file_operations.skill as fo
        monkeypatch.setattr(fo, "get_tasks_dir", lambda: tmp_path)
        wf = tmp_path / "t_dot" / ".github" / "workflows"
        wf.mkdir(parents=True)
        (wf / "ci.yml").write_text("name: CI\nrun: pytest", encoding="utf-8")
        (tmp_path / "t_dot" / ".env").write_text("SECRET=1", encoding="utf-8")

        out = _read_files_snapshot([".github/workflows/ci.yml"], "t_dot")
        assert "name: CI" in out and "=== .github/workflows/ci.yml ===" in out
        # ./ 前缀写法同样不能吞点
        out2 = _read_files_snapshot(["./.env"], "t_dot")
        assert "SECRET=1" in out2

    def test_snapshot_truncates_at_cap(self, tmp_path: Path, monkeypatch):
        """超 cap 截断并提示 search_files 续查（对齐上下文注册 4000 上限）。"""
        import app.agent.skills.file_operations.skill as fo
        monkeypatch.setattr(fo, "get_tasks_dir", lambda: tmp_path)
        (tmp_path / "t2").mkdir()
        (tmp_path / "t2" / "big.py").write_text("x" * 10000, encoding="utf-8")
        out = _read_files_snapshot(["big.py"], "t2", cap=500)
        assert len(out) < 700
        assert "截断" in out and "search_files" in out

    def test_duplicate_read_skip_carries_content(self, monkeypatch):
        """P0 核心契约：duplicate_read 跳过反馈必须带 data.content。"""
        from types import SimpleNamespace

        from app.agent.graphs.main_graph import AgentGraph

        class _Spy:
            def __init__(self):
                self.calls = 0

            async def execute(self, action, params):
                self.calls += 1
                return SimpleNamespace(metadata={}, success=True,
                                       data={"ok": True}, error=None)

        spy = _Spy()
        monkeypatch.setattr(
            "app.agent.skills.core.progressive_loader.get_loader", lambda: spy)

        import app.agent.skills.file_operations.skill as fo
        tasks = Path(__file__).parent.parent.parent / "tasks"
        monkeypatch.setattr(fo, "get_tasks_dir", lambda: tasks)
        task_id = "p0_starve_test"
        (tasks / task_id).mkdir(parents=True, exist_ok=True)
        (tasks / task_id / "app.py").write_text("APP = 1\n", encoding="utf-8")

        g = AgentGraph.__new__(AgentGraph)
        g._session_id = "s"
        g._readback_guard = {}
        g._task_id = None

        read = {"action": "file_operations",
                "params": {"operation": "read", "path": "app.py"}}

        async def run():
            r1 = await g._execute_single_step(read, task_path=task_id,
                                              session_id="s")
            r2 = await g._execute_single_step(read, task_path=task_id,
                                              session_id="s")
            return r1, r2

        r1, r2 = asyncio.run(run())
        assert r1["success"] and spy.calls == 1
        assert r2["success"] and spy.calls == 1, "重复读仍执行了"
        assert r2["data"]["skipped"] == "duplicate_read"
        # P0：回注内容必须在，模型不再被断粮
        assert "APP = 1" in r2["data"].get("content", ""), (
            f"duplicate_read 未回注内容: {r2['data'].keys()}")
        # 行动指令保留（TC-S7-07 契约）
        assert "edit" in r2["data"]["message"] or "写" in r2["data"]["message"]

        import shutil
        shutil.rmtree(tasks / task_id, ignore_errors=True)


# ---------- P0-2: exit_N 带 stdout + 观察反馈 ----------

class TestExitCodeStdout:

    def test_sandbox_error_includes_stdout_tail(self):
        """进程非零退出时 error 必须带 stdout 尾部（pytest 摘要在 stdout）。"""
        r = asyncio.run(sandbox_skill.execute(
            code="import sys\nprint('3 failed, 8 passed in 1.2s')\nsys.exit(1)",
            task_path="p0_exit_test", session_id=""))
        assert r.success is False
        assert str(r.error).startswith("exit_1")
        assert "3 failed, 8 passed" in str(r.error), (
            f"error 丢掉了 stdout: {r.error}")
        # data.stdout 原样保留（上下文注册通道）
        assert "3 failed" in (r.data or {}).get("stdout", "")

    def test_observe_exit_code_not_param_failure(self):
        """exit_N 不再走'工具故障/调整参数重试'——按输出修复后重跑。"""
        obs = asyncio.run(Planner().observe(
            task="跑测试",
            todo={"id": 1, "title": "运行测试套件"},
            action="sandbox",
            params={"file": "run_tests.py"},
            result={"success": False,
                    "error": "exit_1: warning\n--- stdout(尾部) ---\n"
                             "3 failed, 8 passed in 1.2s"},
        ))
        assert obs["completed"] is False
        assert obs["success"] is False
        assert "退出码非 0" in obs["reason"]
        assert "3 failed, 8 passed" in obs["reason"], "反馈必须带失败清单"
        assert "调整参数重试" not in obs["suggestion"]
        assert "stdout" in obs["suggestion"]

    def test_observe_structural_error_keeps_old_contract(self):
        """结构类错误（缺参数）保持旧契约：工具执行失败+调整参数重试
        （test_observation_parse 的 TC 契约不回退）。"""
        obs = asyncio.run(Planner().observe(
            task="搭建 Flask 项目",
            todo={"id": 5, "title": "添加表单校验"},
            action="file_operations",
            params={"operation": "edit", "edits": []},
            result={"success": False,
                    "error": "缺少 old_text 参数（待替换的原文片段）"},
        ))
        assert "工具执行失败" in obs["reason"]
        assert "缺少 old_text" in obs["reason"]
        assert obs["suggestion"] == "调整参数重试"
