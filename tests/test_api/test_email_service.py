"""
邮箱发送与验证码服务单测（阶段1，2026-12-10）

覆盖：纯函数层（生成/限频/渲染/校验状态机）+ 发信层（mock SMTP）。
DB 编排薄层（send_code/verify_code 查库部分）无隔离测试库不在此测，
由生产 e2e 验证（见 TESTCASES TC-S16-20）。
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
import smtplib

from app.core.email_service import (
    CodeVerifyError,
    EmailNotConfiguredError,
    EmailSendError,
    check_send_rate,
    evaluate_code_row,
    generate_code,
    render_code_email,
    send_email,
)
from app.core.security import hash_password
from app.models.email_verification import EmailVerification

NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)


def _row(
    code: str = "123456",
    expires_minutes: int = 5,
    attempts: int = 0,
) -> EmailVerification:
    """内存构造验证码行（不落库）"""
    return EmailVerification(
        email="u@example.com",
        purpose="reset",
        code_hash=hash_password(code),
        expires_at=NOW + timedelta(minutes=expires_minutes),
        attempts=attempts,
    )


class TestGenerateCode:
    def test_six_digits(self):
        code = generate_code()
        assert len(code) == 6
        assert code.isdigit()

    def test_random(self):
        assert len({generate_code() for _ in range(20)}) > 1


class TestSendRate:
    def test_never_sent_allowed(self):
        assert check_send_rate(None, NOW, 60) is True

    def test_within_interval_blocked(self):
        last = NOW - timedelta(seconds=59)
        assert check_send_rate(last, NOW, 60) is False

    def test_interval_reached_allowed(self):
        last = NOW - timedelta(seconds=60)
        assert check_send_rate(last, NOW, 60) is True


class TestRenderCodeEmail:
    def test_contains_code_and_title(self):
        subject, body = render_code_email("654321", "reset", 5)
        assert "654321" in body
        assert "找回密码" in subject

    def test_register_purpose(self):
        subject, _ = render_code_email("111111", "register", 5)
        assert "注册" in subject

    def test_expire_mentioned(self):
        _, body = render_code_email("222222", "bind", 5)
        assert "5 分钟" in body


class TestEvaluateCodeRow:
    def test_no_row(self):
        assert evaluate_code_row(None, "123456", NOW, 5) == (False, False)

    def test_valid_code(self):
        ok, locked = evaluate_code_row(_row(code="123456"), "123456", NOW, 5)
        assert ok is True and locked is False

    def test_wrong_code(self):
        ok, locked = evaluate_code_row(_row(code="123456"), "000000", NOW, 5)
        assert ok is False and locked is False

    def test_expired(self):
        row = _row(code="123456", expires_minutes=-1)
        ok, locked = evaluate_code_row(row, "123456", NOW, 5)
        assert ok is False and locked is False

    def test_locked_after_max_attempts(self):
        row = _row(code="123456", attempts=5)
        ok, locked = evaluate_code_row(row, "123456", NOW, 5)
        assert ok is False and locked is True


class TestSendEmail:
    @pytest.mark.asyncio
    async def test_not_configured_raises(self, monkeypatch):
        """SMTP 未配置 → 明确拒绝（当前生产默认状态）"""
        from app.core.config import get_settings

        s = get_settings()
        assert s.smtp_enabled is False  # 未配置是当前基线
        with pytest.raises(EmailNotConfiguredError):
            await send_email("u@example.com", "t", "b")

    @pytest.mark.asyncio
    async def test_ssl_login_and_send(self, monkeypatch):
        """465 SSL：login + send_message 被调用"""
        fake_settings = MagicMock()
        fake_settings.smtp_enabled = True
        fake_settings.smtp_host = "smtp.126.com"
        fake_settings.smtp_port = 465
        fake_settings.smtp_user = "riffcode@126.com"
        fake_settings.smtp_password = "secret"
        fake_settings.emails_from_email = "riffcode@126.com"

        with patch("app.core.email_service.get_settings", return_value=fake_settings), \
             patch("app.core.email_service.smtplib.SMTP_SSL") as mock_ssl:
            cli = MagicMock()
            mock_ssl.return_value.__enter__.return_value = cli
            await send_email("u@example.com", "您的验证码", "123456")

        mock_ssl.assert_called_once_with("smtp.126.com", 465, timeout=15)
        cli.login.assert_called_once_with("riffcode@126.com", "secret")
        cli.send_message.assert_called_once()

    @pytest.mark.asyncio
    async def test_587_starttls(self):
        """非 465 → STARTTLS 路径"""
        fake_settings = MagicMock()
        fake_settings.smtp_enabled = True
        fake_settings.smtp_host = "smtp.example.com"
        fake_settings.smtp_port = 587
        fake_settings.smtp_user = "a@b.c"
        fake_settings.smtp_password = "x"
        fake_settings.emails_from_email = "a@b.c"

        with patch("app.core.email_service.get_settings", return_value=fake_settings), \
             patch("app.core.email_service.smtplib.SMTP") as mock_smtp:
            cli = MagicMock()
            mock_smtp.return_value.__enter__.return_value = cli
            await send_email("u@example.com", "t", "b")

        cli.starttls.assert_called_once()
        cli.login.assert_called_once()

    @pytest.mark.asyncio
    async def test_smtp_error_wrapped(self):
        """SMTP 认证失败 → EmailSendError（不裸抛 535）"""
        fake_settings = MagicMock()
        fake_settings.smtp_enabled = True
        fake_settings.smtp_host = "smtp.126.com"
        fake_settings.smtp_port = 465
        fake_settings.smtp_user = "u"
        fake_settings.smtp_password = "p"
        fake_settings.emails_from_email = "u"

        with patch("app.core.email_service.get_settings", return_value=fake_settings), \
             patch("app.core.email_service.smtplib.SMTP_SSL") as mock_ssl:
            mock_ssl.return_value.__enter__.side_effect = (
                smtplib.SMTPAuthenticationError(535, b"auth failed")
            )
            with pytest.raises(EmailSendError):
                await send_email("u@example.com", "t", "b")
