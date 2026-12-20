"""
邮箱验证码模型模块

注册 / 找回密码 / 绑定邮箱三类用途的验证码统一存储。
验证码只存 bcrypt 哈希，明文仅在生成时随邮件发出一次。

数据库表:
    - email_verifications: 邮箱验证码表
"""

from datetime import datetime

from sqlalchemy import DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, IDMixin, TimestampMixin


class EmailVerification(Base, IDMixin, TimestampMixin):
    """
    邮箱验证码表 (email_verifications)

    一行 = 一次发送。校验时取该 email+purpose 最新一行比对哈希并累计
    attempts，达到上限即拒绝（防暴力猜 6 位码）。

    安全特性:
        - code 只存 bcrypt 哈希，不落明文
        - expires_at 过期（默认 5 分钟，config.email_code_expire_minutes）
        - attempts 猜测次数上限（默认 5 次，config.email_code_max_attempts）
        - 发送限频按 email+purpose 最新行的 created_at 判定
          （默认 60 秒，config.email_code_send_interval_seconds）
    """

    __tablename__ = "email_verifications"

    # 目标邮箱
    email: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        index=True,
        comment="目标邮箱",
    )

    # 用途：register=注册验证 / reset=找回密码 / bind=绑定邮箱
    purpose: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        comment="用途 register|reset|bind",
    )

    # 验证码 bcrypt 哈希（明文只出现在发出的邮件里）
    code_hash: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="验证码bcrypt哈希",
    )

    # 过期时间
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        comment="过期时间",
    )

    # 已尝试次数（校验失败 +1，达到上限锁死该行）
    attempts: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
        comment="已尝试次数",
    )

    # 请求 IP（溯源防刷，可空）
    ip: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        comment="请求IP（溯源防刷）",
    )

    __table_args__ = (
        # 查最新一条（限频 + 校验都按 email+purpose 取最新）
        Index(
            "ix_email_verifications_email_purpose",
            "email",
            "purpose",
        ),
        {"comment": "邮箱验证码"},
    )

    def __repr__(self) -> str:
        return (
            f"<EmailVerification(id={self.id}, email='{self.email}', "
            f"purpose='{self.purpose}', attempts={self.attempts})>"
        )
