"""app.log 落点回归测试（C5，2026-12-19）。

两个根因的回归护栏：
1. 相对 log_file_path 必须锚定 PROJECT_ROOT（config 描述"相对于 backend 目录"），
   不随启动 CWD 漂移；
2. setup_logger 之后 loguru 必须真的写文件——旧代码 `logger.configure(handlers=[])`
   会清空刚加的 sink，app.log 长期 0 字节（三角定位的"日志"一角失效）。
"""

from pathlib import Path

import pytest
from loguru import logger

import app.utils.logger as logger_mod


@pytest.fixture(autouse=True)
def _clean_loguru_sinks():
    """用例结束后清掉本用例加的 sink，避免污染其它测试。"""
    yield
    logger.remove()


def test_relative_log_path_anchored_to_project_root(tmp_path, monkeypatch):
    """相对路径落点锚定 backend 目录，与启动 CWD 无关。"""
    monkeypatch.chdir(tmp_path)  # 切到与仓库无关的 cwd
    p = logger_mod._resolve_log_path("../logs/app.log")
    expected = (logger_mod.PROJECT_ROOT / ".." / "logs" / "app.log")
    assert p.resolve() == expected.resolve()
    # PROJECT_ROOT 即 backend 目录（app/utils/logger.py parents[2]）
    assert (logger_mod.PROJECT_ROOT / "app" / "utils" / "logger.py").exists()


def test_absolute_log_path_kept_as_is():
    """绝对路径原样使用（生产 .env 可用绝对路径覆盖落点）。"""
    assert logger_mod._resolve_log_path("/var/log/aiagent/app.log") == Path(
        "/var/log/aiagent/app.log"
    )


def test_setup_logger_actually_writes_file(tmp_path):
    """setup_logger 后 loguru 能写出文件（防 handlers 被清空的回归）。"""
    log_file = tmp_path / "app.log"
    logger_mod.setup_logger(
        log_level="INFO", log_file_path=str(log_file), enable_console=False
    )
    logger.info("C5-SETUP-LOGGER-MARKER")
    logger.remove()  # 关闭 sink 触发落盘
    assert log_file.exists(), "log 文件未创建"
    assert "C5-SETUP-LOGGER-MARKER" in log_file.read_text()


def test_setup_logger_relative_path_unaffected_by_cwd(tmp_path, monkeypatch):
    """端到端：换 cwd 后相对路径仍写到 PROJECT_ROOT 下的落点。"""
    proj = tmp_path / "backend"
    proj.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setattr(logger_mod, "PROJECT_ROOT", proj)
    monkeypatch.chdir(elsewhere)
    logger_mod.setup_logger(
        log_level="INFO", log_file_path="../logs/app.log", enable_console=False
    )
    logger.info("C5-ANCHOR-MARKER")
    logger.remove()
    log_file = (proj / ".." / "logs" / "app.log").resolve()
    assert log_file.exists(), f"落点漂移：{log_file} 未创建（cwd={elsewhere}）"
    assert "C5-ANCHOR-MARKER" in log_file.read_text()
