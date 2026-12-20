"""熔断分桶 + 半开冷却（2026-12-09，生产复盘 session_1795066602864 11-25 首跑）。

旧缺陷（取证实录）：
- 业务失败与参数形态错计入连续失败——sandbox 2 次假失败（`文件不存在: run_tests.py`
  + `exit_1` 测试没过）攒满阈值 → 正确形状的 code 调用被 CONSECUTIVE_FAILURE 连拒 2 轮，
  pytest 从头到尾没跑成，用户随后 4 次"重新执行"；
- 计数是进程单例且 reset() 无生产调用路径 → 拒绝窗一旦打开就焊死到进程重启。

新契约：
1. 豁免清单（config tool_fail_exempt_codes + detail 文案兜底）不进熔断计数；
2. 达阈值开拒绝窗（cooldown 秒），冷却结束自动放行一次探测（半开）：
   探测失败刷新窗口，成功清零——工具不可能被焊死；
3. cooldown<=0 = 旧行为（永久熔断直到成功一次）。

用例只增不减：本文件全部为新增（tests/TESTCASES.md TC-S16-15）。
"""

import asyncio
import time

import pytest

from app.agent.skills.guard import tool_guard
from app.core.config import get_settings


@pytest.fixture(autouse=True)
def _clean_guard(monkeypatch):
    """熔断计数跨用例隔离；默认 limit=2、auto 审批。"""
    tool_guard.reset()
    monkeypatch.setattr(get_settings(), "tool_consecutive_fail_limit", 2)
    monkeypatch.setattr(get_settings(), "tool_approval_mode", "auto")
    yield
    tool_guard.reset()


def _trip(name: str = "search") -> None:
    """把指定工具打到阈值（2 次真实 begin→finish 失败）。"""
    for i in range(2):
        assert tool_guard.begin(name, {"query": "q"}) is None
        tool_guard.finish(name, ok=False, detail=f"fail{i}",
                          error_code="EXEC_FAILED")
    assert tool_guard.get_fail_count(name) == 2


def test_exit_nonzero_not_counted():
    """exit_N（进程真跑了、测试没过）不计数，不因测试失败焊死工具。"""
    for i in range(4):
        tool_guard.finish("sandbox", ok=False,
                          error_code="EXIT_NONZERO",
                          detail=f"exit_1: {i} failed")
    assert tool_guard.get_fail_count("sandbox") == 0
    # 阈值 2 下熔断从未触发：正确形状的调用不受阻
    assert tool_guard.begin("sandbox", {"code": "print(1)"}) is None


def test_file_missing_detail_not_counted():
    """参数形态错（模型指错文件）走 detail 文案兜底，不计数。"""
    for _ in range(3):
        tool_guard.finish("sandbox", ok=False, error_code=None,
                          detail="文件不存在: run_tests.py")
    assert tool_guard.get_fail_count("sandbox") == 0
    assert tool_guard.begin("sandbox", {"file": "run_tests.py"}) is None


def test_exempt_codes_not_counted():
    """配置豁免清单里的结构类 code 不计数（MISSING_PARAM 等）。"""
    for code in ("MISSING_PARAM", "INVALID_TYPE", "PATH_ESCAPE"):
        tool_guard.finish("file_operations", ok=False, error_code=code,
                          detail="bad params")
        assert tool_guard.get_fail_count("file_operations") == 0, code
    assert tool_guard.begin(
        "file_operations", {"operation": "read", "path": "a.py"}) is None


def test_operational_failure_still_trips_breaker():
    """真故障（EXEC_FAILED）照常计数、照常熔断——分桶不放走坏工具。"""
    _trip("search")
    d = tool_guard.begin("search", {"query": "q"})
    assert d is not None
    assert d["error_code"] == "CONSECUTIVE_FAILURE"
    assert "换一种达成方式" in d["message"]


def test_half_open_probe_after_cooldown(monkeypatch):
    """冷却到期放行一次探测：探测失败刷新窗口，成功清零。"""
    monkeypatch.setattr(get_settings(), "tool_consecutive_fail_cooldown", 1)
    _trip("search")

    # 冷却窗内：拒绝
    d = tool_guard.begin("search", {"query": "q"})
    assert d is not None and d["error_code"] == "CONSECUTIVE_FAILURE"

    # 冷却结束：半开放行（旧行为此处焊死到进程重启）
    time.sleep(1.05)
    assert tool_guard.begin("search", {"query": "q"}) is None
    # 探测再失败 → 计数刷新 + 窗口重开
    tool_guard.finish("search", ok=False, detail="probe fail",
                      error_code="EXEC_FAILED")
    d2 = tool_guard.begin("search", {"query": "q"})
    assert d2 is not None and d2["error_code"] == "CONSECUTIVE_FAILURE"

    # 探测成功 → 清零恢复
    time.sleep(1.05)
    assert tool_guard.begin("search", {"query": "q"}) is None
    tool_guard.finish("search", ok=True)
    assert tool_guard.get_fail_count("search") == 0
    assert tool_guard.begin("search", {"query": "q"}) is None


def test_cooldown_zero_keeps_legacy_permanent(monkeypatch):
    """cooldown<=0 = 旧行为：达阈值后持续拒绝直到成功一次。"""
    monkeypatch.setattr(get_settings(), "tool_consecutive_fail_cooldown", 0)
    _trip("search")
    for _ in range(3):
        d = tool_guard.begin("search", {"query": "q"})
        assert d is not None and d["error_code"] == "CONSECUTIVE_FAILURE"
    # 成功一次仍然恢复
    tool_guard.finish("search", ok=True)
    assert tool_guard.begin("search", {"query": "q"}) is None


def test_reset_clears_open_window():
    """reset() 连拒绝窗一起清（测试/管理端契约）。"""
    _trip("search")
    assert tool_guard.begin("search", {"query": "q"}) is not None
    tool_guard.reset()
    assert tool_guard.get_fail_count("search") == 0
    assert tool_guard.begin("search", {"query": "q"}) is None


def test_sandbox_exit_nonzero_stamped(tmp_path):
    """sandbox 非零退出 → error_code=EXIT_NONZERO（真实子进程）。"""
    from app.agent.skills.sandbox.skill import execute

    r = asyncio.run(execute(
        code="import sys; print('boom'); sys.exit(3)",
        task_path=str(tmp_path),
    ))
    assert r.success is False
    assert (r.error or "").startswith("exit_3")
    assert r.error_code == "EXIT_NONZERO"
    # 计数不受影响 → 不会因测试没过触发熔断
    tool_guard.finish("sandbox", ok=False, detail=r.error,
                      error_code=r.error_code)
    assert tool_guard.get_fail_count("sandbox") == 0
