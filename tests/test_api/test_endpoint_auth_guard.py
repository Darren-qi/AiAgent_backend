"""
端点归属校验单测（2026-12-10 登出泄漏修复）

覆盖 agent.py 的 _assert_session_owner / _assert_task_owner：
未登录 401、管理员放行、非本人 404、无行（无法判定归属）404。
DB 查询用 patch AsyncSessionLocal 的假 session，不依赖真实库。
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import ProgrammingError  # noqa: F401  (保持依赖显式)


class _Row:
    """假的查询结果行"""

    def __init__(self, user_id):
        self.user_id = user_id


def _fake_session(row):
    """构造返回 row 的假 AsyncSessionLocal 上下文"""

    class _Ctx:
        async def __aenter__(self):
            s = MagicMock()
            result = MagicMock()
            result.scalar_one_or_none.return_value = row
            s.execute = AsyncMock(return_value=result)
            return s

        async def __aexit__(self, *exc):
            return False

    return _Ctx


@pytest.mark.asyncio
async def test_no_user_401():
    from app.api.v1.endpoints.agent import _assert_session_owner

    with pytest.raises(HTTPException) as e:
        await _assert_session_owner("s1", None)
    assert e.value.status_code == 401


@pytest.mark.asyncio
async def test_admin_bypass():
    from app.api.v1.endpoints.agent import _assert_session_owner

    # admin 直接放行：不应触碰 DB（不 patch 任何东西也不会炸）
    await _assert_session_owner("s1", {"id": 1, "role": "admin"})


@pytest.mark.asyncio
async def test_not_owner_404():
    from app.api.v1.endpoints.agent import _assert_session_owner

    with patch("app.api.v1.endpoints.agent.AsyncSessionLocal",
               _fake_session(_Row(user_id=999))):
        with pytest.raises(HTTPException) as e:
            await _assert_session_owner("s1", {"id": 1, "role": "user"})
    assert e.value.status_code == 404


@pytest.mark.asyncio
async def test_orphan_session_404():
    """sessions 无行（无法判定归属）按 404 处理，不放行。"""
    from app.api.v1.endpoints.agent import _assert_session_owner

    with patch("app.api.v1.endpoints.agent.AsyncSessionLocal",
               _fake_session(None)):
        with pytest.raises(HTTPException) as e:
            await _assert_session_owner("s1", {"id": 1, "role": "user"})
    assert e.value.status_code == 404


@pytest.mark.asyncio
async def test_owner_pass():
    from app.api.v1.endpoints.agent import _assert_session_owner

    with patch("app.api.v1.endpoints.agent.AsyncSessionLocal",
               _fake_session(_Row(user_id=1))):
        await _assert_session_owner("s1", {"id": 1, "role": "user"})


@pytest.mark.asyncio
async def test_task_owner_checks():
    from app.api.v1.endpoints.agent import _assert_task_owner

    # 未登录 401
    with pytest.raises(HTTPException) as e:
        await _assert_task_owner("task_1", None)
    assert e.value.status_code == 401

    # 非本人 404
    with patch("app.api.v1.endpoints.agent.AsyncSessionLocal",
               _fake_session(_Row(user_id=7))):
        with pytest.raises(HTTPException) as e2:
            await _assert_task_owner("task_1", {"id": 1, "role": "user"})
    assert e2.value.status_code == 404
