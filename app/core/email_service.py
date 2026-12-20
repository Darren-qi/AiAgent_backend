"""
邮箱发送与验证码服务（阶段1：邮箱找回闭环的发信底座，2026-12-10）

分层：
    - 纯函数层：generate_code / check_send_rate / 渲染模板——单测覆盖
    - 发信层：send_email（465 SSL / 587 STARTTLS，同步 smtplib 经
      asyncio.to_thread 包装），SMTP 未配置直接拒绝（不静默吞）
    - DB 编排薄层：EmailVerificationService（限频查行、哈希比对、
      一次性作废），只做确定性 CRUD

安全：
    - 验证码 bcrypt 哈希入库，明文只出现在邮件里
    - 限频（同邮箱同用途最小间隔）防接口被刷成邮件轰炸器
    - 猜测次数上限，达标抛 CodeVerifyError
    - 发信失败删行，限频额度不被白吃
"""

import asyncio
import secrets
import smtplib
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.text import MIMEText

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import hash_password, verify_password
from app.models.email_verification import EmailVerification


# =========================================
# 异常
# =========================================

class EmailNotConfiguredError(RuntimeError):
    """SMTP 未配置（smtp_enabled=False）——拒绝发送，不静默跳过"""


class EmailSendError(RuntimeError):
    """SMTP 发信失败（网络/认证/风控拒绝）"""


class RateLimitError(RuntimeError):
    """发送过于频繁（同邮箱同用途未到最小间隔）"""


class CodeVerifyError(RuntimeError):
    """验证码尝试次数超限（区别于普通不匹配，给用户明确提示）"""


# =========================================
# 纯函数层
# =========================================

def generate_code(length: int = 6) -> str:
    """生成数字验证码（secrets 密码学安全随机）"""
    return "".join(secrets.choice("0123456789") for _ in range(length))


def check_send_rate(
    last_sent_at: datetime | None,
    now: datetime,
    interval_seconds: int,
) -> bool:
    """
    发送限频判定：允许发送返回 True。
    - 从未发过 → 允许
    - 距上次发送 ≥ interval_seconds → 允许
    """
    if last_sent_at is None:
        return True
    return (now - last_sent_at).total_seconds() >= interval_seconds


_CODE_EMAIL_TITLES = {
    "register": "注册验证码",
    "reset": "找回密码验证码",
    "bind": "绑定邮箱验证码",
}


def render_code_email(code: str, purpose: str, expire_minutes: int) -> tuple[str, str]:
    """
    渲染验证码邮件：返回 (subject, plain_body)。
    purpose 文案映射是确定性查表（非判断/筛选逻辑，代码只做确定性操作）。
    """
    title = _CODE_EMAIL_TITLES.get(purpose, "验证码")
    subject = f"【RiffCode】{title}"
    body = (
        f"您的验证码是：{code}\n\n"
        f"{expire_minutes} 分钟内有效，请勿转发给他人。\n"
        f"如非本人操作请忽略本邮件。\n\n"
        f"— RiffCode 平台"
    )
    return subject, body


# =========================================
# 发信层
# =========================================

async def send_email(to: str, subject: str, body: str) -> None:
    """
    SMTP 发信。465 走 SSL，其余端口 STARTTLS。
    未配置 → EmailNotConfiguredError；失败 → EmailSendError。
    """
    s = get_settings()
    if not s.smtp_enabled:
        if s.email_dev_echo:
            # 开发回显（显式开关，生产 .env 不设即永不触发）
            import logging

            logging.getLogger(__name__).warning(
                "[DEV ECHO] 邮件未真发 to=%s subject=%s body=%r", to, subject, body
            )
            return
        raise EmailNotConfiguredError(
            "SMTP 未配置（.env 缺 smtp_host/smtp_user/smtp_password）"
        )

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = str(Header(subject, "utf-8"))
    msg["From"] = s.emails_from_email or s.smtp_user
    msg["To"] = to

    def _send_sync() -> None:
        if s.smtp_port == 465:
            with smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=15) as cli:
                cli.login(s.smtp_user, s.smtp_password)
                cli.send_message(msg)
        else:
            with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as cli:
                cli.starttls()
                cli.login(s.smtp_user, s.smtp_password)
                cli.send_message(msg)

    try:
        await asyncio.to_thread(_send_sync)
    except (smtplib.SMTPException, OSError) as e:
        raise EmailSendError(f"发信失败: {e}") from e


# =========================================
# DB 编排薄层
# =========================================

def evaluate_code_row(
    row: EmailVerification | None,
    code: str,
    now: datetime,
    max_attempts: int,
) -> tuple[bool, bool]:
    """
    校验状态机（纯函数）：返回 (ok, locked)。
    - 无行 / 过期 / 不匹配 → (False, False)：普通错误
    - 尝试次数超限 → (False, True)：锁定，调用方应抛 CodeVerifyError
    - 通过 → (True, False)
    """
    if row is None:
        return False, False
    if row.expires_at < now:
        return False, False
    if row.attempts >= max_attempts:
        return False, True
    return verify_password(code, row.code_hash), False


class EmailVerificationService:
    """验证码存取/限频/校验（薄层：查行 → 纯函数判定 → 回写）"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def _latest(self, email: str, purpose: str) -> EmailVerification | None:
        stmt = (
            select(EmailVerification)
            .where(
                EmailVerification.email == email,
                EmailVerification.purpose == purpose,
            )
            .order_by(EmailVerification.id.desc())
            .limit(1)
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def send_code(self, email: str, purpose: str, ip: str | None = None) -> None:
        """
        生成并发送验证码。顺序：限频 → 落库 → 发信（失败删行回滚）。
        """
        s = get_settings()
        now = datetime.now(timezone.utc)
        last = await self._latest(email, purpose)
        if not check_send_rate(
            last.created_at if last else None,
            now,
            s.email_code_send_interval_seconds,
        ):
            raise RateLimitError("发送过于频繁，请稍后再试")

        code = generate_code()
        row = EmailVerification(
            email=email,
            purpose=purpose,
            code_hash=hash_password(code),
            expires_at=now + timedelta(minutes=s.email_code_expire_minutes),
            attempts=0,
            ip=ip,
        )
        self.db.add(row)
        await self.db.commit()

        subject, body = render_code_email(
            code, purpose, s.email_code_expire_minutes
        )
        try:
            await send_email(email, subject, body)
        except Exception:
            # 发信失败删行：限频额度不被一次失败白吃，用户可立即重试
            await self.db.delete(row)
            await self.db.commit()
            raise

    async def verify_code(self, email: str, purpose: str, code: str) -> bool:
        """
        校验验证码（取最新行）：
        - 无行/过期/不匹配 → False（普通错误）
        - 尝试次数超限 → CodeVerifyError（明确提示重新获取）
        - 校验成功 → 删行（一次性，防重放）
        """
        s = get_settings()
        now = datetime.now(timezone.utc)
        row = await self._latest(email, purpose)
        ok, locked = evaluate_code_row(
            row, code, now, s.email_code_max_attempts
        )
        if locked:
            raise CodeVerifyError("尝试次数过多，请重新获取验证码")
        if row is None or not ok:
            # 普通失败也要累计猜测（row 存在且未过期时）
            if row is not None and row.expires_at >= now:
                row.attempts += 1
                await self.db.commit()
            return False

        # 校验成功：删行（一次性，防重放）
        await self.db.delete(row)
        await self.db.commit()
        return True
