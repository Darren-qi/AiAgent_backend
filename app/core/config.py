"""
Pydantic 配置模块

定义应用配置，支持开发和生产两套配置。
核心变量从根目录 config.py 加载，其余使用默认值。
"""

from functools import lru_cache
from typing import List

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

import config as dev_config


def _build_database_url(db: dict, async_driver: bool = True) -> str:
    """构建数据库连接 URL"""
    driver = "postgresql+asyncpg" if async_driver else "postgresql"
    return f"{driver}://{db['user']}:{db['password']}@{db['host']}:{db['port']}/{db['name']}"


class Settings(BaseSettings):
    """
    应用配置类

    核心变量从根目录 config.py 加载，其余使用默认值。
    """

    model_config = SettingsConfigDict(
        extra="ignore",  # 忽略额外字段
    )

    # =========================================
    # 应用信息
    # =========================================
    app_name: str = Field(default="RiffCode", description="应用名称")
    app_version: str = Field(default="1.0.0", description="应用版本")
    app_description: str = Field(default="RiffCode Backend API", description="应用描述")

    # 环境标识: development | production
    environment: str = Field(default="development", description="运行环境")

    # 调试模式（生产环境应设为 False）
    debug: bool = Field(default=True, description="是否开启调试模式")

    # 允许的 CORS 源（逗号分隔）
    allowed_origins: str = Field(default="http://localhost:3000", description="允许的CORS源")

    @property
    def cors_origins(self) -> List[str]:
        """解析 CORS 源字符串为列表"""
        return [origin.strip() for origin in self.allowed_origins.split(",") if origin.strip()]

    @property
    def is_production(self) -> bool:
        """判断是否为生产环境"""
        return self.environment == "production"

    @property
    def is_development(self) -> bool:
        """判断是否为开发环境"""
        return self.environment == "development"

    # =========================================
    # 服务器配置
    # =========================================
    host: str = Field(default="0.0.0.0", description="服务器主机")
    port: int = Field(default=8000, ge=1, le=65535, description="服务器端口")

    # =========================================
    # 数据库配置
    # =========================================
    # 异步数据库连接（用于 FastAPI 异步操作）
    database_url: str = Field(
        default=_build_database_url(dev_config.database, async_driver=True),
        description="异步数据库连接URL"
    )

    # 同步数据库连接（用于 Alembic 迁移）
    database_url_sync: str = Field(
        default=_build_database_url(dev_config.database, async_driver=False),
        description="同步数据库连接URL"
    )

    # 连接池配置
    db_pool_size: int = Field(default=10, ge=1, description="数据库连接池大小")
    db_max_overflow: int = Field(default=20, ge=0, description="数据库连接池最大溢出")

    # =========================================
    # Redis 配置
    # =========================================
    redis_url: str = Field(default="redis://localhost:6379/0", description="Redis连接URL")
    cache_expire_seconds: int = Field(default=3600, ge=0, description="缓存过期时间(秒)")

    # =========================================
    # JWT 认证配置
    # =========================================
    secret_key: str = Field(
        default=dev_config.secret_key,
        description="JWT签名密钥"
    )
    algorithm: str = Field(
        default=dev_config.algorithm,
        description="JWT加密算法"
    )

    # Token 过期时间
    access_token_expire_minutes: int = Field(
        default=dev_config.access_token_expire_minutes,
        ge=1,
        description="访问令牌过期时间(分钟)"
    )
    refresh_token_expire_days: int = Field(
        default=dev_config.refresh_token_expire_days,
        ge=1,
        description="刷新令牌过期时间(天)"
    )

    # =========================================
    # 邮件配置（可选功能）
    # =========================================
    smtp_host: str = Field(default="", description="SMTP服务器地址")
    smtp_port: int = Field(default=587, description="SMTP服务器端口")
    smtp_user: str = Field(default="", description="SMTP用户名")
    smtp_password: str = Field(default="", description="SMTP密码")
    emails_from_email: str = Field(default="", description="发件人邮箱")

    @property
    def smtp_enabled(self) -> bool:
        """判断 SMTP 是否已配置"""
        return bool(self.smtp_host and self.smtp_user and self.smtp_password)

    # 邮箱验证码策略（注册/找回密码/绑定邮箱共用，2026-12-10 阶段1）
    email_code_expire_minutes: int = Field(
        default=5, ge=1, le=60, description="验证码有效期(分钟)"
    )
    email_code_max_attempts: int = Field(
        default=5, ge=1, le=20, description="验证码最大尝试次数"
    )
    email_code_send_interval_seconds: int = Field(
        default=60, ge=10, description="同邮箱同用途发送最小间隔(秒)"
    )
    # 开发回显：SMTP 未配置时把验证码打到日志代替真发信（本地全链路测试用）。
    # 显式开关：生产 .env 不设此项即永不回显，防验证码落生产日志。
    email_dev_echo: bool = Field(
        default=False, description="SMTP未配置时验证码回显到日志（仅开发）"
    )

    # =========================================
    # 日志配置
    # =========================================
    log_level: str = Field(default="INFO", description="日志级别")
    log_file_path: str = Field(
        default="../logs/app.log",
        description="日志文件路径（相对于 backend 目录）"
    )

    # =========================================
    # 上下文管理器（app/agent/context 的 ContextManager）
    # =========================================
    context_max_tokens: int = Field(default=128000, description="上下文 token 预算（2026-11-12 定 150K，同日修订对齐 deepseek-chat 窗口 128K：上限=触发点）")
    context_compress_trigger_ratio: float = Field(default=1.0, description="恰好用满 128K 才触发压缩")
    context_compress_target_ratio: float = Field(default=0.5, description="压缩回目标比例")
    context_protect_recent_steps: int = Field(default=2, description="最近 N step 保护")
    context_turn_compress_min_steps: int = Field(default=10, description="长循环折叠阈值")
    context_external_store: str = Field(default="memory", description="外部存储（当前仅 memory；其他值静默回落 memory）")
    context_recall_enabled: bool = Field(default=True, description="是否启用跨步召回")
    context_recall_mode: str = Field(default="trigger+vector", description="off|trigger_only|trigger+vector")
    context_similarity_threshold: float = Field(default=0.5, description="向量召回相似度阈值")

    def build_context_config(self):
        """构建 ContextManager 配置（延迟导入避免循环依赖）。"""
        from app.agent.context import ContextConfig, RecallConfig
        return ContextConfig(
            max_tokens=self.context_max_tokens,
            compress_trigger_ratio=self.context_compress_trigger_ratio,
            compress_target_ratio=self.context_compress_target_ratio,
            protect_recent_steps=self.context_protect_recent_steps,
            turn_compress_min_steps=self.context_turn_compress_min_steps,
            external_store=self.context_external_store,
            recall=RecallConfig(
                enabled=self.context_recall_enabled,
                mode=self.context_recall_mode,
                similarity_threshold=self.context_similarity_threshold,
            ),
        )

    # =========================================
    # 工具层 Harness 守卫（阶段三 RunGuard，2026-11-17）
    # =========================================
    tool_approval_mode: str = Field(
        default="auto",
        description="工具审批门：auto=放行（一期默认，留钩）；deny=拒绝 write/exec/network 风险技能"
    )
    tool_consecutive_fail_limit: int = Field(
        default=2,
        description="工具级连续失败熔断阈值：连续失败 N 次后第 N+1 次调用被拒（与调用级同 call_key≥3 并存）"
    )
    tool_consecutive_fail_cooldown: int = Field(
        default=120,
        description="熔断冷却秒数：达阈值后拒绝窗只持续该时长，冷却结束自动放行一次探测（半开）；"
                    "<=0 = 永久熔断直到成功一次（旧行为）",
    )
    tool_fail_exempt_codes: str = Field(
        default="AMBIGUOUS_SIDE_EFFECT,MISSING_PARAM,INVALID_TYPE,PATH_ESCAPE,EXIT_NONZERO",
        description="不计入连续失败熔断的 error_code（业务结果/参数形态错不算工具故障）",
    )
    observe_fast_max_chars: int = Field(
        default=2000,
        description="observe 快路径阈值：写类动作成功且 data 序列化 ≤N 字符时确定性直填、"
        "不调 LLM observe；超长/读类/判不了走 LLM 兜底（阶段三 2026-12-09）",
    )
    tool_deny_risks: str = Field(
        default="",
        description="阶段四：风险级黑名单，逗号分隔（如 network,exec）；默认空=不过滤"
    )

    # =========================================
    # 配置验证
    # =========================================
    @field_validator("environment")
    @classmethod
    def validate_environment(cls, v: str) -> str:
        """验证环境标识"""
        allowed = {"development", "production", "staging", "test"}
        if v not in allowed:
            raise ValueError(f"environment 必须是 {allowed} 之一")
        return v

    @field_validator("tool_approval_mode")
    @classmethod
    def validate_tool_approval_mode(cls, v: str) -> str:
        """验证工具审批门模式"""
        allowed = {"auto", "deny"}
        if v not in allowed:
            raise ValueError(f"tool_approval_mode 必须是 {allowed} 之一")
        return v

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        """验证日志级别"""
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        v_upper = v.upper()
        if v_upper not in allowed:
            raise ValueError(f"log_level 必须是 {allowed} 之一")
        return v_upper


@lru_cache()  # 缓存配置实例，避免重复读取环境变量
def get_settings() -> Settings:
    """
    获取配置单例

    使用 lru_cache 缓存配置实例，整个应用生命周期内只加载一次。
    """
    return Settings()
