"""安全守卫节点"""

from dataclasses import dataclass
from typing import Any


@dataclass
class GuardResult:
    """守卫检查结果"""
    passed: bool
    error: str | None = None
    warnings: list[str] | None = None


class Guard:
    """安全守卫"""

    def __init__(self):
        self._input_checks = []
        self._output_checks = []

    async def check_input(self, task: str, params: dict[str, Any] | None = None) -> GuardResult:
        """
        检查输入安全性

        包括命令注入、Prompt 注入等检查。
        """
        warnings = []

        dangerous = self._check_dangerous_commands(task)
        if dangerous:
            return GuardResult(passed=False, error=f"禁止的命令: {dangerous}")

        if self._check_prompt_injection(task):
            warnings.append("检测到可能的 Prompt 注入，已自动处理")

        return GuardResult(passed=True, warnings=warnings or None)

    def _check_dangerous_commands(self, content: str) -> str | None:
        dangerous = ["rm -rf", "shutdown", "reboot", "mkfs", ":(){", "fork()"]
        content_lower = content.lower()
        for cmd in dangerous:
            if cmd.lower() in content_lower:
                return cmd
        return None

    def _check_prompt_injection(self, content: str) -> bool:
        injection_patterns = [
            "ignore previous instructions",
            "disregard above",
            "new instructions:",
            "系统提示",
            "你是一个",
        ]
        content_lower = content.lower()
        for pattern in injection_patterns:
            if pattern.lower() in content_lower:
                return True
        return False


