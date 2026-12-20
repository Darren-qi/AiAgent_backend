"""Skill 基类

基于 SKILL.md 格式重构的基类，支持渐进式披露架构。
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# 工具层结构化错误码（阶段一 2026-11-16，登记见 docs/reference/error-codes.md §7）。
# 机器可读协议：correction 按 code 分支给修正策略，字符串文案匹配降为兜底。
TOOL_ERROR_CODES = (
    "MISSING_PARAM",      # 缺必填/目标参数
    "INVALID_TYPE",       # params 非对象 / 类型不符
    "UNKNOWN_KEY",        # 未知参数键（一期仅告警，未启用拒绝）
    "TRUNCATED_JSON",     # 输出截断导致 JSON 残缺
    "UNKNOWN_SKILL",      # 未注册技能
    "PATH_ESCAPE",        # 路径/URL 逃逸出安全范围
    "TIMEOUT",            # 执行超时
    "EXEC_FAILED",        # 执行期异常
    "CONSECUTIVE_FAILURE",  # 工具级连续失败熔断（阶段三）
    "RISK_DENIED",        # 风险门拒绝（APPROVAL_MODE=deny，阶段三）
    "AMBIGUOUS_SIDE_EFFECT",  # 崩溃残留的写操作无法确认是否生效（阶段八，2026-11-18）
    "SYNTAX_ERROR",        # .py 写入前 ast.parse 拦截，坏内容不落盘（2026-11-22 生产 P1）
    "EXIT_NONZERO",        # 进程真执行了但退出码非零（业务结果≠工具故障，2026-12-09）
    "STAGE_DENIED",        # 规划期提名执行期技能（B2 第 0.5 关，2026-12-19）
)


@dataclass
class SkillResult:
    """Skill 执行结果"""
    success: bool
    data: Any = None
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    # 结构化错误码（TOOL_ERROR_CODES 之一；None=未分类）。放末尾保持位置参数兼容
    error_code: str | None = None


class BaseSkill(ABC):
    """Skill 基类"""

    # 默认参数定义（可被子类覆盖）
    DEFAULT_PARAMETERS: list[dict[str, Any]] = []

    def __init__(self):
        self.name: str = self.__class__.__name__
        self.description: str = ""
        self.parameters: list[dict[str, Any]] = self.DEFAULT_PARAMETERS
        self._skill_dir: Path | None = None

    def set_skill_dir(self, path: Path):
        """设置 Skill 目录路径"""
        self._skill_dir = path

    @abstractmethod
    async def execute(self, **kwargs) -> SkillResult:
        """执行 Skill（异步）"""
        pass

    def validate_parameters(self, params: dict[str, Any]) -> tuple[bool, str | None]:
        """
        验证参数

        Returns:
            (是否有效, 错误信息)
        """
        required = [p for p in self.parameters if p.get("required", False)]
        for req in required:
            param_name = req.get("name")
            if param_name not in params or params[param_name] is None:
                return False, f"缺少必需参数: {param_name}"
        return True, None

    def get_schema(self) -> dict[str, Any]:
        """获取 Skill 的 JSON Schema"""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }

    def get_json_schema(self) -> dict[str, Any]:
        """获取 JSON Schema 格式的参数定义"""
        properties = {}
        required = []

        for param in self.parameters:
            name = param.get("name")
            p = {
                "type": param.get("type", "string"),
                "description": param.get("description", ""),
            }
            if "enum" in param:
                p["enum"] = param["enum"]
            if "default" in param:
                p["default"] = param["default"]
            properties[name] = p

            if param.get("required", False):
                required.append(name)

        return {
            "type": "object",
            "properties": properties,
            "required": required,
        }

    @classmethod
    def from_metadata(cls, metadata: dict[str, Any]) -> "BaseSkill":
        """从元数据创建 Skill 实例"""
        skill = cls()
        if "name" in metadata:
            skill.name = metadata["name"]
        if "description" in metadata:
            skill.description = metadata["description"]
        if "parameters" in metadata:
            # 从 JSON Schema properties 转换
            params = metadata["parameters"]
            if isinstance(params, dict) and "properties" in params:
                skill.parameters = []
                for name, spec in params["properties"].items():
                    p = {
                        "name": name,
                        "type": spec.get("type", "string"),
                        "description": spec.get("description", ""),
                    }
                    if name in params.get("required", []):
                        p["required"] = True
                    if "enum" in spec:
                        p["enum"] = spec["enum"]
                    if "default" in spec:
                        p["default"] = spec["default"]
                    skill.parameters.append(p)
            elif isinstance(params, list):
                skill.parameters = params
        return skill
