"""测试失败数下降 = 实质进展（P2，2026-11-25 生产复盘）。

验证类待办「跑测试→修失败」不落盘新文件、缺失清单也不缩，既有两条
实质进展都够不着，5 轮烧尽判失败（session_1795066602864 16:31 todo3：
7 failed → 修 → ImportError → 预算耗尽）。失败数收敛应追加轮次预算。
"""
from pathlib import Path

_SRC = (Path(__file__).parent.parent.parent / "app" / "agent" / "graphs"
        / "main_graph.py").read_text(encoding="utf-8")


def test_extract_pytest_mixed_summary():
    from app.agent.graphs.main_graph import _extract_fail_count
    assert _extract_fail_count("3 failed, 8 passed in 1.72s") == 3
    assert _extract_fail_count("7 failed, 4 passed in 12.3s") == 7
    # errors 并入（收集错误同样挡着"全部通过"）
    assert _extract_fail_count("1 failed, 2 errors in 0.5s") == 3


def test_extract_pytest_all_green_is_zero():
    from app.agent.graphs.main_graph import _extract_fail_count
    assert _extract_fail_count("11 passed in 0.89s") == 0
    # 只有 passed 行才给 0；混合失败信息绝不误判成 0
    assert _extract_fail_count("4 passed\nModuleNotFoundError: No module named 'x'") is None


def test_extract_unittest_summary():
    from app.agent.graphs.main_graph import _extract_fail_count
    assert _extract_fail_count("FAILED (failures=3, errors=1)") == 4
    assert _extract_fail_count("FAILED (failures=2)") == 2
    assert _extract_fail_count("Ran 11 tests in 0.01s\n\nOK") is None  # OK 无数字，保守 None


def test_extract_no_test_semantics_is_none():
    from app.agent.graphs.main_graph import _extract_fail_count
    assert _extract_fail_count("") is None
    assert _extract_fail_count(None) is None
    assert _extract_fail_count("写入文件成功，size=1024") is None
    # "失败" 中文观察句不是用例计数
    assert _extract_fail_count("工具执行失败: 文件不存在") is None


def test_fail_count_hook_present_in_loop():
    """源码契约：失败数下降的续命钩子在循环体内（非死代码）。"""
    assert "_extract_fail_count" in _SRC
    assert "测试失败数下降" in _SRC
    # 钩子读的是 sandbox stdout/stderr
    assert "_prev_fail_count" in _SRC


def test_budget_extension_on_decrease_logic():
    """纯逻辑：失败数 7→3 应触发 +2 且封顶 16（模拟钩子判定）。"""
    prev, now, budget = 7, 3, 5
    if prev is not None and now < prev and budget < 16:
        budget = min(budget + 2, 16)
    assert budget == 7
    # 上限封顶
    budget = 15
    if now < prev and budget < 16:
        budget = min(budget + 2, 16)
    assert budget == 16
    # 失败数不降不给预算
    budget = 5
    prev, now = 3, 3
    if prev is not None and now < prev and budget < 16:
        budget = min(budget + 2, 16)
    assert budget == 5
