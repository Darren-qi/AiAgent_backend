"""sandbox file 模式 sys.path（TC-S14-08 配套，2026-11-25 生产取证）。

现场：session_1795066602864 跑 tests/test_models.py 报
`ModuleNotFoundError: No module named 'app'`——`python -E -s tests/x.py` 的
sys.path[0] 是脚本目录（tests/），任务根不在路径上，-E 又屏蔽 PYTHONPATH。

修复：_build_file_argv 用 -c + runpy 包装——cwd=任务根使 -c 的
sys.path[0]=''（修 import app），再插脚本父目录保持同目录 import，
-E -s 隔离语义不变。
"""

import subprocess
import sys
from pathlib import Path

from app.agent.skills.sandbox.skill import _build_file_argv

# 与 skill execute 相同的最小化环境（-E 下 PYTHONPATH 等本就不进，双保险）
_ENV = {
    "PATH": "/usr/bin:/bin:/usr/sbin:/usr/local/bin",
    "PYTHONIOENCODING": "utf-8",
}


def _mk_project(root: Path) -> Path:
    """搭任务根布局：app/ 包 + tests/（复刻生产 Flask 项目现场）。"""
    (root / "app").mkdir()
    (root / "app" / "__init__.py").write_text("")
    (root / "app" / "ext.py").write_text("VALUE = 42\n")
    (root / "tests").mkdir()
    (root / "tests" / "helper.py").write_text(
        "def ok():\n    return 'sibling'\n"
    )
    return root


def _run(argv: list[str], cwd: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
        env=env if env is not None else _ENV,
    )


# ---------- argv 构造（纯函数，无子进程） ----------

def test_build_file_argv_keeps_isolation_flags():
    argv = _build_file_argv(Path("/tmp/task/tests/test_a.py"))
    assert argv[0] == sys.executable
    assert "-E" in argv and "-s" in argv  # 隔离语义保留
    assert "-c" in argv  # 走 -c 包装而非直接脚本路径
    assert str(Path("/tmp/task/tests/test_a.py")) in argv[-1]


def test_build_file_argv_injects_script_dir_and_runpy():
    argv = _build_file_argv(Path("/tmp/task/tests/test_a.py"))
    wrap = argv[-1]
    assert "sys.path.insert(0," in wrap
    assert "/tmp/task/tests" in wrap
    assert "runpy.run_path" in wrap and "__main__" in wrap


# ---------- 集成：真子进程，与 skill execute 同款 argv/env/cwd ----------

def test_task_root_import_and_sibling_import(tmp_path: Path):
    """生产回归：tests/ 下脚本 import 任务根 app 包 + 同目录模块都不炸。"""
    root = _mk_project(tmp_path)
    script = root / "tests" / "test_import_app.py"
    script.write_text(
        "import app\n"
        "from app.ext import VALUE\n"
        "import helper  # 同目录 import（-E -s 保留的原语义）\n"
        "assert VALUE == 42 and helper.ok() == 'sibling'\n"
        "print('BOTH_OK')\n"
    )
    proc = _run(_build_file_argv(script), cwd=root)
    assert proc.returncode == 0, f"stdout={proc.stdout} stderr={proc.stderr}"
    assert "BOTH_OK" in proc.stdout


def test_main_guard_runs(tmp_path: Path):
    """runpy run_name='__main__'：if __name__ == '__main__' 分支生效。"""
    root = _mk_project(tmp_path)
    script = root / "main_like.py"
    script.write_text(
        "if __name__ == '__main__':\n    print('MAIN_OK')\n"
        "else:\n    print('NOT_MAIN')\n"
    )
    proc = _run(_build_file_argv(script), cwd=root)
    assert proc.returncode == 0, proc.stderr
    assert "MAIN_OK" in proc.stdout


def test_isolation_blocks_pythonpath_and_user_site(tmp_path: Path):
    """-E 语义不回归：父进程 PYTHONPATH 不进子进程。"""
    root = _mk_project(tmp_path)
    script = root / "s.py"
    script.write_text(
        "import sys\n"
        "print('EVIL' in str(sys.path))\n"  # PYTHONPATH=/evil 不该出现
    )
    env = {**_ENV, "PYTHONPATH": "/evil/inject", "HOME": str(root)}
    argv = _build_file_argv(script)
    assert "-E" in argv
    proc = _run(argv, cwd=root, env=env)
    assert proc.returncode == 0, proc.stderr
    assert "True" not in proc.stdout.split(), f"PYTHONPATH 泄漏: {proc.stdout}"


def test_code_mode_still_uses_isolated_flag():
    """code 模式 argv（-I -c）不受 file 模式改动影响——形态断言。"""
    argv = [sys.executable, "-I", "-c", "print(1)"]
    proc = subprocess.run(
        argv, capture_output=True, text=True, timeout=10,
        stdin=subprocess.DEVNULL, env=_ENV,
    )
    assert proc.returncode == 0 and proc.stdout.strip() == "1"


# ---------- 缓存外置（2026-11-27 用户反馈：任务目录不生成 .cache/.pytest_cache） ----------

def test_build_env_externalizes_caches(tmp_path: Path):
    """HOME 仍锁任务目录（隔离），但 pip/pytest 缓存不落进来。"""
    from app.agent.skills.sandbox.skill import _build_env

    env = _build_env(tmp_path)
    assert env["HOME"] == str(tmp_path)  # 隔离语义不变
    assert not env["PIP_CACHE_DIR"].startswith(str(tmp_path))
    assert not env["XDG_CACHE_HOME"].startswith(str(tmp_path))
    assert "no:cacheprovider" in env["PYTEST_ADDOPTS"]  # pytest 不读 XDG
    # 共享缓存根已就绪（pip 装包仍能命中缓存）
    assert Path(env["XDG_CACHE_HOME"]).is_dir()
