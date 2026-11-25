"""sandbox 别名参数重写（TC-S16-05 配套，2026-11-25 生产取证）。

现场：session_1795066602864（task auto_project_1795066608）模型给 sandbox
自造 shell 风格键——{'command','workdir'}、{'exec','timeout'}，两次都在
执行前被 params_invalid 拦截（MISSING_PARAM），白烧两轮 correction 才换对键。

修复：_ensure_required_params 增加 sandbox 分支——code/file 均缺时从
command/exec/script/cmd/python/source 别名按值形态重写（路径→file、代码→code），
并丢弃 workdir 系 skill 不消费的键。重写后 _refresh_params_invalid 重算
自动清 flag，计划可直接进执行。
"""

from app.agent.graphs.nodes.planner import (
    Planner,
    _looks_like_code,
    _looks_like_path,
)
from app.agent.skills.core.progressive_loader import validate_params_structure

TODO = {"id": 1, "title": "运行测试套件"}


def _ensure(params: dict) -> dict:
    return Planner()._ensure_required_params("sandbox", dict(params), TODO)


def test_snippet_rewritten_to_code():
    """command 装 Python 片段 → code，契约放行。"""
    out = _ensure({"command": "print(1 + 1)"})
    assert out.get("code") == "print(1 + 1)"
    assert "command" not in out
    assert validate_params_structure("sandbox", out) is None


def test_path_rewritten_to_file_and_workdir_dropped():
    """script 装路径 + workdir 杂键 → file，workdir 被丢弃。"""
    out = _ensure({"script": "tests/test_models.py", "workdir": "/tmp"})
    assert out.get("file") == "tests/test_models.py"
    assert "workdir" not in out
    assert "script" not in out
    assert validate_params_structure("sandbox", out) is None


def test_bare_py_basename_rewritten_to_file():
    out = _ensure({"exec": "test_calculator.py"})
    assert out.get("file") == "test_calculator.py"
    assert validate_params_structure("sandbox", out) is None


def test_shell_command_not_misfiled():
    """含 shell 元字符的命令既不进 file 也不进 code。

    猜不出形态时保留原别名键——契约在规划期就拦（"缺少目标参数"），
    比放行到 skill 层省一次执行往返；关键是不把命令误塞进 file/code。
    """
    out = _ensure({"command": "pytest tests/ -x || echo fail"})
    assert "file" not in out and "code" not in out
    assert out.get("command") == "pytest tests/ -x || echo fail"
    assert validate_params_structure("sandbox", out) is not None


def test_good_params_untouched():
    """合法 code/file 原样保留，不被别名逻辑改写。"""
    assert _ensure({"code": "print(1)"})["code"] == "print(1)"
    assert _ensure({"file": "tests/test_a.py", "timeout": 30}) == {
        "file": "tests/test_a.py",
        "timeout": 30,
    }


def test_alias_rewrite_clears_params_invalid():
    """坏计划经 ensure + refresh 后 flag 清除（不再触发执行前拦截）。"""
    p = Planner()
    r = p._parse_planning_response(
        "动作: sandbox\n"
        '参数: {"command": "print(1)", "workdir": "/tmp"}\n'
        "原因: 跑一下",
        TODO,
    )
    assert r.get("params_invalid") is True  # 解析层先标坏
    r["params"] = p._ensure_required_params("sandbox", r["params"], TODO)
    p._refresh_params_invalid(r)
    assert not r.get("params_invalid"), f"重写后仍判坏: {r.get('params_invalid_reason')}"
    assert validate_params_structure("sandbox", r["params"]) is None


def test_helper_judges():
    assert _looks_like_path("tests/test_x.py")
    assert _looks_like_path("app.py")
    assert not _looks_like_path("pytest tests/x.py")  # 多 token 是命令
    assert not _looks_like_path("ls && cd /tmp")      # shell 元字符
    assert _looks_like_code("print(1)")
    assert _looks_like_code("import os\nprint(os.name)")
    assert not _looks_like_code("ls -la")
