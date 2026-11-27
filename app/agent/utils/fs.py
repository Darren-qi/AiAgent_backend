"""文件树可见性判定（共享 denylist，2026-11-22 生产 session_1795066602864 P2）。

背景：.env/.env.example/.gitignore 已写盘并进 session_files，但 _walk_dir / list op
用 startswith('.') 一刀切过滤，前端文件树永远看不到——用户要求这是给用户查看的
完整模拟项目，树应与代码编辑器一致（VS Code files.exclude 语义：隐藏 .git/.venv/
__pycache__，显示 .env/.gitignore），dotfile 在前端置灰显示。

对齐清单（VS Code 默认 files.exclude 思路）：按**名**隐藏目录/文件，
**不再**按"点开头"隐藏。故 .env/.gitignore/.editorconfig 返回 False。

依赖方向约束：本模块是叶子包（app/agent/utils 只依赖标准库），graphs/skills/
tools/api 都可 import——勿把该 helper 挪进 graphs/main_graph（skills 反向 import
graphs 会成环；依赖方向是 graphs → skills）。
"""

_HIDDEN_DIRS = frozenset({
    ".git", ".svn", ".hg", ".venv", "venv", "__pycache__", "node_modules",
    ".idea", ".vscode", ".mypy_cache", ".pytest_cache",
    # pip 缓存曾因沙箱 HOME=任务目录落进来（2026-11-25 生产），存量也要隐藏
    ".cache",
})
_HIDDEN_FILES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})


def is_hidden_entry(name: str) -> bool:
    """True = 文件树/list/search 应跳过该条目。

    .env/.gitignore/.env.example/.editorconfig → False（可见）；
    .git/.venv/__pycache__/.DS_Store/node_modules → True（隐藏）。
    注：名为 node_modules 的**文件**也会被隐藏（与 VS Code 行为一致，可接受）。
    """
    return name in _HIDDEN_DIRS or name in _HIDDEN_FILES
