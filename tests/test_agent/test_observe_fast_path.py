"""observe 快路径（阶段三，2026-12-09，生产 57 步任务取证）。

旧缺陷：每轮工具成功后都调一次 LLM observe 判完成（45 次调用里 observe≈9 次），
而"承诺产出文件是否存在"本来就有确定性主闸 _check_promised_files。

新契约（_fast_observe）：
1. 写类动作（file_operations write/create/edit、code_generator、
   add_files_to_project、improve_file）成功且 data ≤ observe_fast_max_chars：
   承诺文件全在磁盘 → 直填已完成；有缺失 → 直填未完成（与主闸同源口径）；
2. 读类/超长/无产出声明/失败/move/delete → 返回 None，调用方走 LLM observe 兜底；
3. 直填结果 files_mentioned 恒为空——不新增承诺文件，主闸判定集合不变。

用例只增不减：本文件全部为新增。
"""
from pathlib import Path

from app.agent.graphs.main_graph import _fast_observe

OK = {"success": True, "data": {"files": ["a.py"], "count": 1}}
FAIL = {"success": False, "error": "boom"}


def test_write_success_all_declared_exist(tmp_path: Path):
    (tmp_path / "a.py").write_text("x = 1", encoding="utf-8")
    obs = _fast_observe(
        "file_operations",
        {"operation": "write", "path": "a.py"},
        OK,
        ["a.py"],
        tmp_path,
    )
    assert obs is not None
    assert obs["completed"] is True
    assert obs["success"] is True
    assert obs["files_mentioned"] == []
    assert "确定性检查" in obs["reason"]


def test_write_success_declared_missing(tmp_path: Path):
    obs = _fast_observe(
        "file_operations",
        {"operation": "write", "path": "a.py"},
        OK,
        ["b.py"],   # 计划承诺的 b.py 还没落盘
        tmp_path,
    )
    assert obs is not None
    assert obs["completed"] is False
    assert obs["success"] is False
    assert "b.py" in obs["reason"]
    assert obs["suggestion"] == "生成缺失文件后重试"


def test_read_action_goes_to_llm(tmp_path: Path):
    (tmp_path / "a.py").write_text("x = 1", encoding="utf-8")
    # 读存在的文件：磁盘判定会误判成"已完成"，必须留给 LLM 语义判断
    assert _fast_observe(
        "file_operations",
        {"operation": "read", "path": "a.py"},
        OK,
        [],
        tmp_path,
    ) is None


def test_move_delete_goes_to_llm(tmp_path: Path):
    # move/delete 后 params.path 指向的文件已不在，磁盘判定会把成功误判成缺失
    assert _fast_observe(
        "file_operations",
        {"operation": "delete", "path": "a.py"},
        OK,
        [],
        tmp_path,
    ) is None
    assert _fast_observe(
        "file_operations",
        {"operation": "move", "path": "a.py", "dest": "b.py"},
        OK,
        [],
        tmp_path,
    ) is None


def test_non_write_actions_goes_to_llm(tmp_path: Path):
    for action in ("sandbox", "search", "general_response", "read_url"):
        assert _fast_observe(action, {"path": "a.py"}, OK, [], tmp_path) is None


def test_failure_returns_none(tmp_path: Path):
    assert _fast_observe(
        "file_operations", {"operation": "write", "path": "a.py"},
        FAIL, ["a.py"], tmp_path,
    ) is None


def test_oversized_output_goes_to_llm(tmp_path: Path, monkeypatch):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "observe_fast_max_chars", 10)
    (tmp_path / "a.py").write_text("x = 1", encoding="utf-8")
    big = {"success": True, "data": {"files": ["a.py"], "content": "y" * 100}}
    assert _fast_observe(
        "file_operations", {"operation": "write", "path": "a.py"},
        big, ["a.py"], tmp_path,
    ) is None


def test_no_declaration_returns_none(tmp_path: Path):
    # 写类动作但没有任何产出声明（无 path/output_path/target_files/written_files）
    assert _fast_observe(
        "code_generator", {}, OK, [], tmp_path,
    ) is None


def test_code_generator_output_path_exists(tmp_path: Path):
    (tmp_path / "out.py").write_text("x = 1", encoding="utf-8")
    obs = _fast_observe(
        "code_generator",
        {"output_path": "out.py"},
        {"success": True, "data": {"path": "out.py"}},
        [],
        tmp_path,
    )
    assert obs is not None and obs["completed"] is True


def test_read_skip_deterministic_true(tmp_path: Path):
    """读被系统跳过（read_after_write/duplicate_read）→ 确定性判本步达成，
    不走 LLM（生产 2026-12-10 task130：LLM 观察把"跳过"编成"未完成"，
    9 轮里 4 轮"发起读→跳过→判false→再读"整轮空转）。"""
    exec_r = {"success": True, "data": {
        "skipped": "read_after_write", "files": ["a.py"],
        "content": "x = 1"}}
    obs = _fast_observe(
        "file_operations", {"operation": "read", "path": "a.py"},
        exec_r, [], tmp_path)
    assert obs is not None
    assert obs["completed"] is True
    assert obs["success"] is True
    assert obs["files_mentioned"] == []
    assert "未走 LLM 观察" in obs["reason"]
    assert "read_after_write" in obs["reason"]


def test_read_skip_with_oversized_content_still_direct(tmp_path: Path):
    """跳过分支先于长度检查：duplicate_read 回注的整文件内容可能远超
    observe_fast_max_chars，仍须直填不退回 LLM。"""
    exec_r = {"success": True, "data": {
        "skipped": "duplicate_read", "content": "y" * 5000}}
    obs = _fast_observe(
        "file_operations", {"operation": "read", "path": "a.py"},
        exec_r, [], tmp_path)
    assert obs is not None and obs["completed"] is True
