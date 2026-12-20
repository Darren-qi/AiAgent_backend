"""
日志配置模块

使用 loguru 配置应用日志，支持：
- 控制台输出（带颜色）
- 文件输出（自动轮转）
- 请求 ID 追踪
"""

import sys
from pathlib import Path

from loguru import logger


# 项目根（app/utils/logger.py → parents[2] == backend 目录）。
# 相对日志路径锚定此处，不随启动 CWD 漂移（C5，2026-12-19）。
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _resolve_log_path(log_file_path: str) -> Path:
    """解析日志文件落点。

    相对路径锚定 PROJECT_ROOT（config 描述"相对于 backend 目录"），
    与启动 CWD 无关；绝对路径原样使用。
    """
    p = Path(log_file_path)
    return p if p.is_absolute() else (PROJECT_ROOT / p)


def setup_logger(
    log_level: str = "INFO",
    log_file_path: str | None = None,
    enable_console: bool = True,
) -> None:
    """
    配置日志系统

    Args:
        log_level: 日志级别 (DEBUG, INFO, WARNING, ERROR, CRITICAL)
        log_file_path: 日志文件路径（可选）
        enable_console: 是否启用控制台输出
    """
    # 移除默认的 handler
    logger.remove()

    # 阶段六：request_id 贯穿——patcher 给每条记录注入 contextvar 里的
    # 请求 ID（懒加载 import 防循环依赖：request_id 模块 import 本模块）
    def _patch_request_id(record: dict) -> None:
        try:
            from app.middleware.request_id import get_request_id
            rid = get_request_id()
        except Exception:  # noqa: BLE001 - 日志注入失败不影响记录本身
            rid = ""
        record["extra"]["request_id"] = rid or "-"

    logger.configure(patcher=_patch_request_id)

    # 配置日志格式
    # 包含时间、日志级别、模块名、行号、请求ID
    format_string = (
        "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
        "<level>{level: <8}</level> | "
        "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> | "
        "<level>[{extra[request_id]}]</level> | "
        "<level>{message}</level>"
    )

    # 控制台输出
    if enable_console:
        logger.add(
            sys.stdout,
            format=format_string,
            level=log_level,
            colorize=True,
            backtrace=True,      # 显示完整的错误追溯
            diagnose=True,       # 显示变量值（调试用）
        )

    # 文件输出
    if log_file_path:
        log_path = _resolve_log_path(log_file_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)

        # 按日期和大小轮转
        logger.add(
            log_path,
            format=format_string,
            level=log_level,
            rotation="10 MB",        # 达到 10MB 时轮转
            retention="30 days",    # 保留 30 天
            compression="zip",       # 压缩旧日志
            backtrace=True,
            diagnose=True,
        )

    # 级别已在各 sink 上设置，这里不要再动 handler。
    # 注意：禁止在此调用 logger.configure(handlers=...)——loguru 的
    # configure(handlers=非 None) 会先移除全部现有 handler，等于把刚加的
    # 控制台/文件 sink 清空（C5 根因：app.log 长期 0 字节）。2026-12-19 修复。


def get_logger(name: str | None = None):
    """
    获取日志记录器

    Args:
        name: 模块名称（用于标识日志来源）

    Returns:
        日志记录器实例
    """
    if name:
        return logger.bind(name=name)
    return logger


# 预配置的日志记录器
# 在 setup_logger() 被调用后使用
app_logger = logger


# =============================================
# 日志便捷函数
# =============================================

def log_debug(message: str, **kwargs) -> None:
    """记录 DEBUG 级别日志"""
    app_logger.debug(message, **kwargs)


def log_info(message: str, **kwargs) -> None:
    """记录 INFO 级别日志"""
    app_logger.info(message, **kwargs)


def log_warning(message: str, **kwargs) -> None:
    """记录 WARNING 级别日志"""
    app_logger.warning(message, **kwargs)


def log_error(message: str, **kwargs) -> None:
    """记录 ERROR 级别日志"""
    app_logger.error(message, **kwargs)


def log_exception(message: str, **kwargs) -> None:
    """记录异常日志（包含堆栈追溯）"""
    app_logger.exception(message, **kwargs)


def log_critical(message: str, **kwargs) -> None:
    """记录 CRITICAL 级别日志"""
    app_logger.critical(message, **kwargs)
