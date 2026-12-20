"""Sandbox Skill - 受限沙箱执行 Python（运行测试/验证脚本）。

安全模型与 AutoGen 后端 security/sandbox.py 的 restricted 模式对齐（本机与
生产均无 Docker，故只实现 restricted）：
  - 无 shell：subprocess.run(argv=[...])，shell=False
  - python -I 隔离模式（不加载用户 site/PYTHONPATH/环境变量）
  - cwd 锁定在任务目录，HOME 也指向该目录（缓存经 PIP/XDG 外置到系统
    临时目录，不污染任务目录——见 _build_env）
  - 最小化环境变量，stdin=DEVNULL
  - 超时强杀，stdout/stderr 截断
受限模式不是强安全边界（代码仍可访问绝对路径），与 AutoGen 后端同一风险面。
文件模式用 -E -s + -c/runpy 包装而非 -I：-I 会把脚本目录排除出 sys.path，
同目录模块（import calculator）会 ModuleNotFoundError；-E -s 仍屏蔽
环境变量与用户 site-packages；-c 在 cwd=任务根下使 sys.path[0]=''，
任务根包（import app）可导入（2026-11-25 生产 ModuleNotFoundError 修复，
详见 _build_file_argv 注释）。
"""

import asyncio
import logging
import subprocess
import sys
import tempfile
from pathlib import Path

from app.agent.skills.core.base_skill import BaseSkill, SkillResult

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30
MAX_TIMEOUT = 60
STDOUT_LIMIT = 8000
STDERR_LIMIT = 4000


def _build_env(workdir: Path) -> dict[str, str]:
    """沙箱最小化环境 + 缓存外置。

    HOME 锁任务目录是隔离设计，但 pip 默认缓存 `$HOME/.cache/pip` 会跟着
    落进任务目录（2026-11-25 生产 .cache/pip/http-v2 污染），pytest 同理
    生成 .pytest_cache。PIP_CACHE_DIR/XDG_CACHE_HOME 指到系统临时目录
    共享缓存（装包仍能命中缓存加速）；pytest 不读 XDG，用 PYTEST_ADDOPTS
    注入 `-p no:cacheprovider`（系统无代码依赖 .pytest_cache/lastfailed）。
    """
    try:
        cache_root = Path(tempfile.gettempdir()) / "aiagent_sandbox_cache"
        cache_root.mkdir(parents=True, exist_ok=True)
    except OSError:
        cache_root = Path(workdir)  # 建不了就退回旧行为，不阻塞执行
    return {
        "PATH": "/usr/bin:/bin:/usr/sbin:/usr/local/bin",
        "HOME": str(workdir),
        "PYTHONIOENCODING": "utf-8",
        "PIP_CACHE_DIR": str(cache_root / "pip"),
        "XDG_CACHE_HOME": str(cache_root),
        "PYTEST_ADDOPTS": "-p no:cacheprovider",
    }


async def _resolve_workdir_async(task_path: str, session_id: str) -> Path:
    from app.agent.skills.file_operations.skill import get_tasks_dir

    base = get_tasks_dir()
    if task_path:
        wd = (base / str(task_path)).resolve()
        if str(wd).startswith(str(base.resolve())):
            wd.mkdir(parents=True, exist_ok=True)
            return wd
    if session_id:
        try:
            from app.agent.tools.session_context import get_session_context

            tp = await get_session_context(session_id, "task_path")
            if tp:
                wd = (base / str(tp)).resolve()
                if str(wd).startswith(str(base.resolve())):
                    wd.mkdir(parents=True, exist_ok=True)
                    return wd
        except Exception as e:
            logger.debug(f"[Sandbox] session task_path 解析失败: {e}")
    wd = base / "sandbox"
    wd.mkdir(parents=True, exist_ok=True)
    return wd


def _build_file_argv(script: Path) -> list[str]:
    """file 模式 argv：-c + runpy 包装，任务根与脚本目录都进 sys.path。

    生产 session_1795066602864：`python -E -s tests/test_x.py` 的
    sys.path[0] 是脚本目录（tests/），任务根不在路径上，`-E` 又屏蔽
    PYTHONPATH → `import app` 必报 ModuleNotFoundError。

    方案（保留 -E -s 隔离语义）：
      - cwd=workdir 下 `-c` 的 sys.path[0]=''（= 任务根），修 import app；
      - 再插脚本父目录，保持原 `-E -s` 依赖的同目录 import（见模块 docstring）；
      - runpy.run_path(run_name='__main__') 让 if __name__ == "__main__" 生效。
    否决的替代方案（勿再引入）：
      - 去 -E 设 PYTHONPATH=workdir：用户 site/环境注入面变大，隔离变弱；
      - 恒 python -m pytest：非 pytest 脚本会崩，且 pytest 未必安装；
      - 任务目录塞 .pth/sitecustomize：污染任务树、影响交付产物。
    已知边缘：sys.argv[0] 由脚本路径变为 -c（runpy 会设 __file__ 正确）。
    """
    wrap = (
        "import runpy,sys;"
        f"sys.path.insert(0,{str(script.parent)!r});"
        f"runpy.run_path({str(script)!r},run_name='__main__')"
    )
    return [sys.executable, "-E", "-s", "-c", wrap]


class SandboxSkill(BaseSkill):
    """沙箱执行 Skill"""

    DEFAULT_PARAMETERS = [
        {"name": "code", "type": "string", "required": False,
         "description": "要执行的 Python 源码（与 file 二选一）"},
        {"name": "file", "type": "string", "required": False,
         "description": "要运行的脚本相对路径，如 test_calculator.py（与 code 二选一）"},
        {"name": "timeout", "type": "integer", "required": False,
         "description": f"超时秒数（默认 {DEFAULT_TIMEOUT}，最大 {MAX_TIMEOUT}）"},
    ]

    def __init__(self):
        super().__init__()
        self.name = "sandbox"
        self.description = "在隔离沙箱中运行 Python 代码或脚本（运行测试/验证），返回 stdout/stderr"
        self.parameters = self.DEFAULT_PARAMETERS

    async def execute(self, **kwargs) -> SkillResult:
        code = (kwargs.get("code") or "").strip()
        file = (kwargs.get("file") or "").strip()
        session_id = kwargs.get("session_id") or ""
        task_path = kwargs.get("task_path") or ""

        try:
            timeout = int(kwargs.get("timeout") or DEFAULT_TIMEOUT)
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT
        timeout = max(1, min(timeout, MAX_TIMEOUT))

        if not code and not file:
            return SkillResult(
                success=False,
                error=(
                    "缺少参数：沙箱只收两种参数之一——\n"
                    '  code = 要执行的 Python 源码（"print(1+1)"）\n'
                    '  file = 任务目录内脚本的相对路径（"tests/test_x.py"，运行它，不是写入）\n'
                    "不支持 exec/command/shell/workdir 等其它参数；服务器未安装 node/npm，"
                    "无法运行 JS/构建命令，请改为用 file 参数写入文件"
                ),
            )

        workdir = await _resolve_workdir_async(task_path, session_id)

        if file:
            # 只允许运行任务目录内的脚本
            script = (workdir / file).resolve()
            if not str(script).startswith(str(workdir.resolve())):
                return SkillResult(success=False, error=f"禁止运行任务目录外的脚本: {file}")
            if not script.exists():
                return SkillResult(success=False, error=f"文件不存在: {file}")
            argv = _build_file_argv(script)
            friendly = f"运行 {Path(file).name}"
        else:
            argv = [sys.executable, "-I", "-c", code]
            friendly = "运行 Python 代码"

        env = _build_env(workdir)

        def _spawn() -> subprocess.CompletedProcess:
            return subprocess.run(
                argv,
                cwd=str(workdir),
                capture_output=True,
                text=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                env=env,
            )

        try:
            proc = await asyncio.to_thread(_spawn)
        except subprocess.TimeoutExpired:
            return SkillResult(
                success=False,
                error=f"timeout: 执行超过 {timeout}s 被终止",
                metadata={"friendly_action": friendly},
            )
        except (OSError, subprocess.SubprocessError) as e:
            return SkillResult(
                success=False,
                error=f"exec_failed: {e}",
                metadata={"friendly_action": friendly},
            )

        stdout = (proc.stdout or "")[-STDOUT_LIMIT:]
        stderr = (proc.stderr or "")[-STDERR_LIMIT:]
        data = {
            "stdout": stdout,
            "stderr": stderr,
            "returncode": proc.returncode,
            "workdir": str(workdir),
            "provider": "restricted",
        }

        if proc.returncode == 0:
            return SkillResult(success=True, data=data, metadata={"friendly_action": friendly})
        # 非零退出：error 必须带 stdout 尾部（2026-11-25 生产 P0：
        # pytest 失败时结果摘要"3 failed, 8 passed"全在 stdout，stderr 只有
        # PytestDeprecationWarning——error 只拼 stderr 时观察快路径把
        # "用例跑挂了"误报成"工具故障: 警告文案"，模型拿不到失败清单被迫重跑）
        _err = f"exit_{proc.returncode}: {stderr or '无 stderr 输出'}"
        _tail = (proc.stdout or "")[-2000:]
        if _tail.strip():
            _err += f"\n--- stdout(尾部) ---\n{_tail}"
        return SkillResult(
            success=False,
            data=data,
            error=_err,
            # 业务结果（进程真跑了、退出码非零）≠ 工具故障：不进熔断计数，
            # 否则"测试没过"攒 2 次就把 sandbox 焊死（2026-12-09 复盘）
            error_code="EXIT_NONZERO",
            metadata={"friendly_action": friendly},
        )


# 导出执行入口
skill = SandboxSkill()


async def execute(**kwargs) -> SkillResult:
    """Skill 执行入口"""
    return await skill.execute(**kwargs)
