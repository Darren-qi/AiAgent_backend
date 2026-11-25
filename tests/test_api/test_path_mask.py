"""服务端绝对路径出口脱敏（2026-11-25 用户反馈：过程信息出现
/www/wwwroot/aiagent/tasks/... 服务器路径，暴露部署结构有被恶意利用风险）。

契约：
- mask_server_paths：任务目录绝对前缀 → 相对 tasks/；服务器根前缀剥除；
- mask_server_paths_deep：递归处理 dict/list/tuple 的键与值；
- 出口接线：SSE on_step/complete/error、get-session 回放、非流式 execute
  都必须过脱敏（源码断言）；DB 与模型侧保持原文（不在出口函数内改库）。
"""

from app.security.output_guard import OutputGuard

g = OutputGuard()


class TestMaskServerPaths:

    def test_tasks_dir_absolute_to_relative(self):
        """任务目录绝对前缀 → tasks/ 相对路径（本地/生产同规则）。"""
        out = g.mask_server_paths(
            "FileNotFoundError: '/www/wwwroot/aiagent/tasks/"
            "auto_project_1795066608/auto_project_1795066608'")
        assert "/www/wwwroot" not in out
        assert "tasks/auto_project_1795066608" in out

    def test_local_tasks_dir_also_masked(self):
        """本地开发的 get_tasks_dir 绝对前缀同样剥除。"""
        from app.agent.skills.file_operations.skill import get_tasks_dir

        td = str(get_tasks_dir()).rstrip("/")
        out = g.mask_server_paths(f"路径 {td}/x.py 不存在")
        assert td not in out
        assert "tasks/x.py" in out

    def test_server_root_stripped(self):
        """非任务目录的服务器根前缀剥除（venv/后端路径等）。"""
        out = g.mask_server_paths(
            'File "/www/wwwroot/aiagent/AiAgent_backend_langgraph/.venv/'
            'lib/python3.12/site-packages/x.py", line 10')
        assert "/www/wwwroot" not in out
        assert "AiAgent_backend_langgraph/.venv" in out

    def test_relative_paths_untouched(self):
        """相对路径与普通文本不动。"""
        s = "读取 src/App.vue 与 tests/test_main.py，CWD 是任务目录"
        assert g.mask_server_paths(s) == s

    def test_empty_and_non_str(self):
        assert g.mask_server_paths("") == ""
        assert g.mask_server_paths(None) is None

    def test_deep_recurses_dict_list_tuple(self):
        obj = {
            "content": "错误: /www/wwwroot/aiagent/tasks/t1/a.py 不存在",
            "params": {"path": "/www/wwwroot/aiagent/tasks/t1/a.py"},
            "steps": [{"message": "/www/wwwroot/aiagent/tasks/t1/b.py"}],
            "n": 42,
            "/www/wwwroot/aiagent/tasks/k": "键也被脱敏",
        }
        out = g.mask_server_paths_deep(obj)
        assert "/www/wwwroot" not in str(out)
        assert out["n"] == 42
        assert out["params"]["path"] == "tasks/t1/a.py"
        assert "tasks/k" in str(list(out.keys()))
        # 结构不被破坏（tuple 转 list 可接受，键序保持）
        assert isinstance(out["steps"], list)


class TestEgressWiring:
    """出口接线源码断言：所有前端可见通道必须过 mask_server_paths。"""

    def _src(self, rel: str) -> str:
        from pathlib import Path
        return (Path(__file__).parents[2] / rel).read_text(encoding="utf-8")

    def test_sse_on_step_masked(self):
        src = self._src("app/api/v1/endpoints/agent.py")
        assert "mask_server_paths_deep(data)" in src, "on_step 出口未脱敏"

    def test_sse_complete_and_error_masked(self):
        src = self._src("app/api/v1/endpoints/agent.py")
        assert "mask_server_paths_deep(result)" in src, "complete 出口未脱敏"
        assert "mask_server_paths(str(e))" in src, "error 出口未脱敏"

    def test_get_session_masked(self):
        src = self._src("app/api/v1/endpoints/agent.py")
        assert '"messages": output_guard.mask_server_paths_deep(messages)' in src, (
            "get-session 回放出口未脱敏")

    def test_db_write_not_in_mask_function(self):
        """脱敏只在出口：mask 函数体内不得写库/改 execution_nodes。"""
        import inspect

        src = inspect.getsource(OutputGuard.mask_server_paths)
        assert "execution_nodes" not in src
        assert "commit" not in src
