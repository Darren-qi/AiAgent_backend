"""file_operations edit（局部替换）专项测试 —— 2026-11-13 上下文/文件修改批次"""

import os
import sys
import time
from pathlib import Path

import pytest

project_root = Path(__file__).parent.parent.parent
sys.path.insert(0, str(project_root / "backend"))
os.environ["TASKS_DIR"] = str(project_root / "tasks")


class TestEditFile:
    """edit：old_text→new_text 局部替换（Hermes patch 同构精简版）"""

    @pytest.fixture(autouse=True)
    async def setup(self):
        from app.agent.skills.file_operations.skill import FileOperationsSkill
        self.skill = FileOperationsSkill()
        self.project = f"test_edit_{int(time.time())}"
        yield
        try:
            import shutil
            d = self.skill._tasks_dir / self.project
            if d.exists():
                shutil.rmtree(d)
        except Exception:
            pass

    async def _write(self, name: str, content: str):
        from app.agent.skills.file_operations.skill import FileOperationsSkill
        r = await FileOperationsSkill().execute(
            operation="write", path=name, content=content,
            task_path=self.project,
        )
        assert r.success, r.error
        return r

    async def _edit(self, **kw):
        from app.agent.skills.file_operations.skill import FileOperationsSkill
        kw.setdefault("task_path", self.project)
        return await FileOperationsSkill().execute(operation="edit", **kw)

    @pytest.mark.asyncio
    async def test_unique_replace(self):
        """唯一命中：只改目标片段，其余逐字不动"""
        await self._write("app.py", "x = 1\ny = 2\nz = 3\n")
        r = await self._edit(path="app.py", old_text="y = 2", new_text="y = 22")
        assert r.success, r.error
        assert r.data["replaced"] == 1 and r.data["matches"] == 1
        body = (self.skill._tasks_dir / self.project / "app.py").read_text()
        assert body == "x = 1\ny = 22\nz = 3\n"

    @pytest.mark.asyncio
    async def test_not_found_error(self):
        """未命中：报错并提示用 search_files/read 定位"""
        await self._write("a.py", "alpha = 1\n")
        r = await self._edit(path="a.py", old_text="beta = 2", new_text="beta = 3")
        assert not r.success
        assert "未找到" in str(r.error)
        assert "search_files" in str(r.error)

    @pytest.mark.asyncio
    async def test_multi_hit_requires_replace_all(self):
        """命中多处且未给 replace_all：拒绝执行，不改文件"""
        await self._write("m.py", "k = 0\nk = 0\nk = 0\n")
        r = await self._edit(path="m.py", old_text="k = 0", new_text="k = 1")
        assert not r.success
        assert "命中" in str(r.error)
        body = (self.skill._tasks_dir / self.project / "m.py").read_text()
        assert body == "k = 0\nk = 0\nk = 0\n", "失败不得改文件"

    @pytest.mark.asyncio
    async def test_replace_all(self):
        """命中多处 + replace_all=true：全部替换"""
        await self._write("m2.py", "k = 0\nk = 0\n")
        r = await self._edit(path="m2.py", old_text="k = 0", new_text="k = 9",
                             replace_all=True)
        assert r.success, r.error
        assert r.data["replaced"] == 2
        body = (self.skill._tasks_dir / self.project / "m2.py").read_text()
        assert body == "k = 9\nk = 9\n"

    @pytest.mark.asyncio
    async def test_missing_old_text_param(self):
        await self._write("c.py", "c = 1\n")
        r = await self._edit(path="c.py", new_text="x")
        assert not r.success and "old_text" in str(r.error)

    @pytest.mark.asyncio
    async def test_nonexistent_file_error(self):
        """edit 只能改已有文件；新文件给 write 的指引"""
        r = await self._edit(path="ghost.py", old_text="a", new_text="b")
        assert not r.success
        assert "不存在" in str(r.error) and "write" in str(r.error)

    @pytest.mark.asyncio
    async def test_path_safety(self):
        """任务目录外绝对路径被拒"""
        r = await self._edit(path="/etc/hosts", old_text="x", new_text="y")
        assert not r.success
        assert "安全检查" in str(r.error)

    @pytest.mark.asyncio
    async def test_alias_maps_to_edit(self):
        """edit_file/patch 别名 → edit 局部替换（而非静默全量 write）"""
        await self._write("al.py", "keep = True\nchange = 1\n")
        r = await self.skill.execute(
            operation="edit_file", path="al.py",
            old_text="change = 1", new_text="change = 2",
            task_path=self.project,
        )
        assert r.success, r.error
        assert r.data["operation"] == "edit"
        body = (self.skill._tasks_dir / self.project / "al.py").read_text()
        assert body == "keep = True\nchange = 2\n"

    @pytest.mark.asyncio
    async def test_multiline_exact_match(self):
        """多行片段逐字匹配（含缩进换行）"""
        await self._write("f.py", "def f():\n    return 1\n\n\ndef g():\n    return 2\n")
        r = await self._edit(
            path="f.py",
            old_text="def f():\n    return 1",
            new_text="def f():\n    return 100",
        )
        assert r.success, r.error
        body = (self.skill._tasks_dir / self.project / "f.py").read_text()
        assert "return 100" in body and "return 2" in body


class TestSyntaxGate:
    """写前语法闸（2026-11-22 生产 session_1795066602864 P1）。

    事故形状：edit 把 `if not SECRET_KEY:` 顶到模块层截断类体——该形状
    ast.parse 通过（语法合法），运行时 import 才 NameError，由 F821 层拦截。
    """

    @pytest.fixture(autouse=True)
    async def setup(self):
        from app.agent.skills.file_operations.skill import FileOperationsSkill
        self.skill = FileOperationsSkill()
        self.project = f"test_syntax_{int(time.time())}"
        yield
        try:
            import shutil
            d = self.skill._tasks_dir / self.project
            if d.exists():
                shutil.rmtree(d)
        except Exception:
            pass

    async def _write(self, name: str, content: str):
        from app.agent.skills.file_operations.skill import FileOperationsSkill
        return await FileOperationsSkill().execute(
            operation="write", path=name, content=content,
            task_path=self.project,
        )

    @pytest.mark.asyncio
    async def test_write_bad_syntax_rejected(self):
        """真语法错误（缺冒号）→ 拒绝且文件不落盘"""
        r = await self._write("bad.py", "def f(:\n    pass\n")
        assert not r.success
        assert r.error_code == "SYNTAX_ERROR"
        assert "语法错误" in str(r.error) and "保持原状" in str(r.error)
        assert not (self.skill._tasks_dir / self.project / "bad.py").exists()

    @pytest.mark.asyncio
    async def test_write_undefined_name_rejected(self):
        """语法合法但未定义名称（F821）→ 拒绝且文件不落盘"""
        r = await self._write("undef.py", "print(undefined_thing)\n")
        assert not r.success
        assert r.error_code == "SYNTAX_ERROR"
        assert "未定义" in str(r.error)
        assert not (self.skill._tasks_dir / self.project / "undef.py").exists()

    @pytest.mark.asyncio
    async def test_edit_incident_shape_rejected_file_unchanged(self):
        """复现 2026-11-22 生产事故：缩进错位 edit → 拒绝，磁盘逐字节不变"""
        good = (
            "import os\n\n\nclass BaseConfig:\n"
            '    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-default")\n'
            "    SQLALCHEMY_TRACK_MODIFICATIONS = False\n"
        )
        w = await self._write("config.py", good)
        assert w.success, w.error
        # 模型的坏 new_text：if 顶格 → 截断类体（事故原形状）
        r = await self._edit_for_syntax(
            path="config.py",
            old_text='    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-default")',
            new_text=(
                '    SECRET_KEY = os.environ.get("SECRET_KEY")\n'
                "if not SECRET_KEY:\n"
                '    raise RuntimeError("missing")\n'
                "    SQLALCHEMY_TRACK_MODIFICATIONS = False"
            ),
        )
        assert not r.success
        assert r.error_code == "SYNTAX_ERROR"
        body = (self.skill._tasks_dir / self.project / "config.py").read_text()
        assert body == good, "坏内容不得落盘，磁盘必须逐字节保持原状"

    @pytest.mark.asyncio
    async def test_edit_valid_still_succeeds(self):
        """合法 edit 不受影响（回归）"""
        await self._write("ok.py", "x = 1\ny = 2\n")
        r = await self._edit_for_syntax(path="ok.py", old_text="x = 1", new_text="x = 11")
        assert r.success, r.error
        body = (self.skill._tasks_dir / self.project / "ok.py").read_text()
        assert body == "x = 11\ny = 2\n"

    @pytest.mark.asyncio
    async def test_non_py_not_gated(self):
        """非 .py 不过闸：.env 怪内容照常写入"""
        r = await self._write(".env", "SECRET_KEY=dev\nBROKEN=（（（\n")
        assert r.success, r.error

    async def _edit_for_syntax(self, **kw):
        from app.agent.skills.file_operations.skill import FileOperationsSkill
        kw.setdefault("task_path", self.project)
        return await FileOperationsSkill().execute(operation="edit", **kw)
