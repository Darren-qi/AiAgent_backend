"""输出安全检查"""

import re


class OutputGuard:
    """输出安全检查器"""

    def __init__(self):
        self.sensitive_patterns = [
            r"api[_-]?key['\"]?\s*[:=]\s*['\"]?[\w-]+",
            r"password['\"]?\s*[:=]\s*['\"]?[\w!@#$%^&*()]+",
            r"secret['\"]?\s*[:=]\s*['\"]?[\w-]+",
            r"token['\"]?\s*[:=]\s*['\"]?[\w.-]+",
            r"sk-[\w]+",
            r"ak-[\w]+",
        ]

    def check(self, content: str) -> tuple[bool, str | None]:
        """
        检查输出内容是否包含敏感信息

        Returns:
            (is_safe, warning_message)
        """
        if not content:
            return True, None

        for pattern in self.sensitive_patterns:
            match = re.search(pattern, content, re.IGNORECASE)
            if match:
                return False, f"输出可能包含敏感信息: {match.group()[:20]}..."

        return True, None

    def mask_sensitive(self, content: str) -> str:
        """遮蔽敏感信息"""
        masked = content

        masked = re.sub(r"sk-[\w]+", "[API_KEY_MASKED]", masked, flags=re.IGNORECASE)
        masked = re.sub(r"ak-[\w]+", "[API_KEY_MASKED]", masked, flags=re.IGNORECASE)
        masked = re.sub(
            r"(password|secret|token|api_key)\s*[:=]\s*['\"]?([\w!@#$%^&*()-]+)",
            r"\1: [MASKED]",
            masked,
            flags=re.IGNORECASE
        )

        return masked

    def sanitize_html(self, content: str) -> str:
        """清理 HTML"""
        content = re.sub(r"<script[^>]*>.*?</script>", "", content, flags=re.IGNORECASE | re.DOTALL)
        content = re.sub(r"<iframe[^>]*>.*?</iframe>", "", content, flags=re.IGNORECASE | re.DOTALL)
        content = re.sub(r"on\w+\s*=\s*['\"][^'\"]*['\"]", "", content, flags=re.IGNORECASE)
        return content

    # 服务器部署根前缀（长→短顺序剥离；只在出口用，模型侧/DB 不脱）
    _SERVER_ROOTS = (
        "/www/wwwroot/aiagent/",
        "/www/wwwroot/",
        "/www/",
        "/home/ubuntu/",
        "/root/",
    )

    def mask_server_paths(self, content: str) -> str:
        """剥离服务端绝对路径前缀（2026-11-25 用户反馈：过程信息出现
        /www/wwwroot/aiagent/tasks/... 服务器路径，暴露部署结构有被
        恶意利用风险）。

        规则：
        1. 任务目录绝对前缀（get_tasks_dir()，本地/生产同规则）→ 相对 `tasks/`；
        2. 已知服务器根前缀依次剥除（只留相对部分，如
           `/www/wwwroot/aiagent/AiAgent_backend_langgraph/.venv/...`
           → `AiAgent_backend_langgraph/.venv/...`）。
        只在前端可见出口（SSE/get-session）调用；模型执行上下文与 DB
        保持原路径（模型排障需要，DB 是服务端内部数据）。
        """
        if not content or not isinstance(content, str):
            return content
        try:
            from app.agent.skills.file_operations.skill import get_tasks_dir

            td = str(get_tasks_dir()).rstrip("/")
            if td:
                content = content.replace(td + "/", "tasks/")
                content = content.replace(td, "tasks")
        except Exception:  # noqa: BLE001 - 脱敏失败不阻塞输出
            pass
        for root in self._SERVER_ROOTS:
            if root in content:
                content = content.replace(root, "")
        return content

    def mask_server_paths_deep(self, obj):
        """递归脱敏 dict/list/tuple 中的所有字符串值与键。"""
        if isinstance(obj, str):
            return self.mask_server_paths(obj)
        if isinstance(obj, dict):
            return {
                (self.mask_server_paths(k) if isinstance(k, str) else k):
                    self.mask_server_paths_deep(v)
                for k, v in obj.items()
            }
        if isinstance(obj, (list, tuple)):
            return [self.mask_server_paths_deep(v) for v in obj]
        return obj
