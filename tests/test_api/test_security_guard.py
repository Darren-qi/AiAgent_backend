"""verify_password 不可识别 hash 守卫（2026-12-10）。

独立成文件：test_auth.py 被 conftest _SKIP_MODULES 按文件名整文件跳过
（历史缺 client fixture），守卫是纯函数测试必须真跑。
背景：SSO 自动建号 hashed_password='!'（api/deps.py _provision_user），
passlib verify 对不可识别 hash 抛 UnknownHashError → 密码登录/改密码 500
（2026-12-10 生产 qi.yunhe 实测）。守卫后按"密码不匹配"返回 False。
"""
from app.core.security import hash_password, verify_password


def test_placeholder_hash_returns_false_not_raise():
    """占位符 '!' 不抛异常，返回 False。"""
    assert verify_password("any", "!") is False


def test_empty_and_none_hash_returns_false():
    assert verify_password("any", "") is False
    assert verify_password("any", None) is False


def test_garbage_hash_returns_false():
    assert verify_password("any", "not-a-hash") is False


def test_bcrypt_roundtrip_unchanged():
    """bcrypt 正常路径不受守卫影响（回归：登录/改密码主链路）。"""
    h = hash_password("pw_123")
    assert verify_password("pw_123", h) is True
    assert verify_password("wrong", h) is False
