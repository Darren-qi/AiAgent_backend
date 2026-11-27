"""dotfile 可见性 denylist 测试（2026-11-22 生产 session_1795066602864 P2）。

事故：.env/.env.example/.gitignore 写盘成功但 _walk_dir/list 用 startswith('.')
一刀切过滤，前端文件树永远看不到 → 用户以为"没生成文件"。
修复：共享 denylist（VS Code files.exclude 语义），.env 可见、.git/.venv 隐藏。
"""

import os
import sys
import time
from pathlib import Path

import pytest

project_root = Path(__file__).parent.parent.parent
sys.path.insert(0, str(project_root / "backend"))
os.environ["TASKS_DIR"] = str(project_root / "tasks")


class TestIsHiddenEntry:
    """is_hidden_entry 判定矩阵"""

    def test_dotfiles_visible(self):
        from app.agent.utils.fs import is_hidden_entry
        for name in (".env", ".env.example", ".env.local", ".gitignore",
                     ".gitattributes", ".editorconfig", ".npmrc", ".dockerignore"):
            assert not is_hidden_entry(name), f"{name} 应可见"

    def test_editor_noise_hidden(self):
        from app.agent.utils.fs import is_hidden_entry
        for name in (".git", ".svn", ".hg", ".venv", "venv", "__pycache__",
                     "node_modules", ".idea", ".vscode", ".mypy_cache",
                     ".pytest_cache", ".DS_Store", "Thumbs.db", "desktop.ini",
                     ".cache"):
            assert is_hidden_entry(name), f"{name} 应隐藏"

    def test_normal_files_visible(self):
        from app.agent.utils.fs import is_hidden_entry
        for name in ("config.py", "app", "README.md", "requirements.txt"):
            assert not is_hidden_entry(name)


class TestWalkDirDotfiles:
    """_walk_dir（运行时 project_tree SSE 与会话恢复 _build_task_tree 同源）"""

    @pytest.fixture(autouse=True)
    def tmp_tree(self, tmp_path):
        (tmp_path / ".env").write_text("K=1\n")
        (tmp_path / ".env.example").write_text("K=\n")
        (tmp_path / ".gitignore").write_text("*.db\n")
        (tmp_path / "config.py").write_text("x = 1\n")
        (tmp_path / ".git").mkdir()
        (tmp_path / ".git" / "config").write_text("")
        (tmp_path / ".venv").mkdir()
        (tmp_path / "__pycache__").mkdir()
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "main.py").write_text("")
        yield tmp_path

    def test_walk_dir_shows_dotfiles_hides_noise(self, tmp_tree):
        from app.agent.graphs.main_graph import _walk_dir
        children = _walk_dir(tmp_tree, tmp_tree)
        names = {c["name"] for c in children}
        # dotfile 可见
        assert ".env" in names
        assert ".env.example" in names
        assert ".gitignore" in names
        # 普通文件/目录可见
        assert "config.py" in names
        assert "sub" in names
        # 编辑器噪音隐藏
        assert ".git" not in names
        assert ".venv" not in names
        assert "__pycache__" not in names

    def test_walk_dir_recurses_subdir(self, tmp_tree):
        from app.agent.graphs.main_graph import _walk_dir
        children = _walk_dir(tmp_tree, tmp_tree)
        sub = next(c for c in children if c["name"] == "sub")
        assert {c["name"] for c in sub["children"]} == {"main.py"}


class TestListOpDotfiles:
    """file_operations list 操作（planner 规则 12 承诺"根目录含隐藏文件"）"""

    @pytest.fixture(autouse=True)
    async def setup(self):
        from app.agent.skills.file_operations.skill import FileOperationsSkill
        self.skill = FileOperationsSkill()
        self.project = f"test_hidden_{int(time.time())}"
        yield
        try:
            import shutil
            d = self.skill._tasks_dir / self.project
            if d.exists():
                shutil.rmtree(d)
        except Exception:
            pass

    @pytest.mark.asyncio
    async def test_list_shows_dotfiles_hides_noise(self):
        for name, content in ((".env", "K=1\n"), (".gitignore", "*.db\n"),
                              ("config.py", "x = 1\n")):
            r = await self.skill.execute(
                operation="write", path=name, content=content,
                task_path=self.project)
            assert r.success, r.error
        # 手工放一个噪音目录（write 建不了空目录）
        (self.skill._tasks_dir / self.project / ".venv").mkdir(exist_ok=True)

        r = await self.skill.execute(operation="list", path=".",
                                     task_path=self.project)
        assert r.success, r.error
        names = {i["name"] for i in r.data["items"]}
        assert ".env" in names, "list 必须含 .env（与 planner 规则 12 一致）"
        assert ".gitignore" in names
        assert "config.py" in names
        assert ".venv" not in names


class TestSearchSkipDir:
    """search_files 能搜 .env 内容（找 SECRET_KEY 场景）"""

    def test_skip_dir_matrix(self):
        from app.agent.skills.search_files.skill import SearchFilesSkill
        assert not SearchFilesSkill._skip_dir(".env")
        assert not SearchFilesSkill._skip_dir(".gitignore")
        assert not SearchFilesSkill._skip_dir("config.py")
        assert SearchFilesSkill._skip_dir(".git")
        assert SearchFilesSkill._skip_dir("__pycache__")
        assert SearchFilesSkill._skip_dir("node_modules")
