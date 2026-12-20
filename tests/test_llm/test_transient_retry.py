"""B1 层1（TC-S16-24）：LLM 单请求瞬态重试。

覆盖：
1. _is_transient_llm_error 判定（429/5xx status、类名、包装文案、链回溯、非瞬态）
2. 429 一次后成功 → 重试并返回（sleep 被 patch 不真等）
3. 连续瞬态错误耗尽重试次数 → 抛原异常
4. 非瞬态错误（如鉴权 401/参数错）→ 立即抛、不重试
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.agent.llm import factory as factory_mod
from app.agent.llm.factory import LLMFactory, _is_transient_llm_error
from app.agent.llm.types import LLMResponse, ModelConfig, ModelProvider


@pytest.fixture(autouse=True)
def _fast_retry(monkeypatch):
    """测试里不真睡：退避改为 0s。"""
    monkeypatch.setattr(factory_mod, "_RETRY_DELAYS", (0.0, 0.0))


# ── 1. 判定函数 ──────────────────────────────────────────────

class TestIsTransient:
    def test_rate_limit_status(self):
        class E(Exception):
            status_code = 429
        assert _is_transient_llm_error(E("rate limited"))

    def test_5xx_status(self):
        class E(Exception):
            status_code = 503
        assert _is_transient_llm_error(E("unavailable"))

    def test_httpx_style_response_status(self):
        class Resp:
            status_code = 502
        class E(Exception):
            response = Resp()
        assert _is_transient_llm_error(E("bad gateway"))

    def test_timeout_class_name(self):
        class ReadTimeout(Exception):
            pass
        assert _is_transient_llm_error(ReadTimeout("read timed out"))

    def test_wrapped_cause_chain(self):
        """provider 把原始 429 异常包进 RuntimeError（__cause__ 链）。"""
        class RateLimitError(Exception):
            status_code = 429
        try:
            raise RateLimitError("429 Too Many Requests")
        except RateLimitError as inner:
            outer = RuntimeError(f"DeepSeek API 调用失败: {inner}")
            outer.__cause__ = inner
        assert _is_transient_llm_error(outer)

    def test_wrapped_by_context(self):
        """raise ... from None 场景走 __context__。"""
        class ServiceUnavailable(Exception):
            status_code = 503
        try:
            raise ServiceUnavailable("503")
        except ServiceUnavailable:
            try:
                raise RuntimeError("call failed")
            except RuntimeError as wrapped:
                assert _is_transient_llm_error(wrapped)

    def test_error_code_text_signal(self):
        assert _is_transient_llm_error(
            RuntimeError("API error code: 429 exceeded"))

    def test_non_transient_auth_error(self):
        class E(Exception):
            status_code = 401
        assert not _is_transient_llm_error(E("invalid api key"))

    def test_non_transient_value_error(self):
        assert not _is_transient_llm_error(ValueError("bad request body"))

    def test_budget_error_not_transient(self):
        assert not _is_transient_llm_error(
            RuntimeError("预算不足，当前状态: EXHAUSTED"))


# ── 2-4. chat() 重试行为 ─────────────────────────────────────

def _make_factory() -> LLMFactory:
    factory = LLMFactory.get_instance()
    cfg = ModelConfig(
        name="test-model",
        provider=ModelProvider.DEEPSEEK,
        display_name="Test",
        input_cost_per_1k=0.000001,
        output_cost_per_1k=0.000002,
    )
    factory.router.select_model = (
        lambda strategy=None, required_capabilities=None: cfg)
    return factory


def _ok_response() -> LLMResponse:
    return LLMResponse(
        content="ok", model="test-model", provider=ModelProvider.DEEPSEEK,
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        cost=0.001, latency_ms=1.0,
    )


class RateLimitError(Exception):
    status_code = 429


class AuthError(Exception):
    status_code = 401


def _install_provider(factory, side_effect):
    mock_provider = MagicMock()
    if isinstance(side_effect, list):
        # 逐次行为序列（如 [异常, 正常响应]）
        mock_provider.chat = AsyncMock(side_effect=side_effect)
    elif isinstance(side_effect, BaseException) or callable(side_effect):
        # 异常实例 → 每次 raise；函数 → 按 mock 语义走 side_effect
        mock_provider.chat = AsyncMock(side_effect=side_effect)
    else:
        mock_provider.chat = AsyncMock(return_value=side_effect)
    factory._provider_instances[ModelProvider.DEEPSEEK] = mock_provider
    return mock_provider


class TestChatRetry:
    @pytest.mark.asyncio
    async def test_transient_then_success(self):
        """429 一次 → 重试成功，共 2 次调用。"""
        factory = _make_factory()
        prov = _install_provider(
            factory, [RateLimitError("429"), _ok_response()])
        out = await factory.chat([{"role": "user", "content": "hi"}])
        assert out.content == "ok"
        assert prov.chat.await_count == 2

    @pytest.mark.asyncio
    async def test_transient_exhausted_raises_original(self):
        """连续瞬态 → 3 次调用后抛原异常。"""
        factory = _make_factory()
        prov = _install_provider(factory, RateLimitError("429"))
        with pytest.raises(RateLimitError):
            await factory.chat([{"role": "user", "content": "hi"}])
        assert prov.chat.await_count == 3  # 1 + 2 重试

    @pytest.mark.asyncio
    async def test_non_transient_raises_immediately(self):
        """401 → 只调 1 次，立即抛。"""
        factory = _make_factory()
        prov = _install_provider(factory, AuthError("invalid key"))
        with pytest.raises(AuthError):
            await factory.chat([{"role": "user", "content": "hi"}])
        assert prov.chat.await_count == 1

    @pytest.mark.asyncio
    async def test_success_first_try_no_extra_calls(self):
        factory = _make_factory()
        prov = _install_provider(factory, _ok_response())
        out = await factory.chat([{"role": "user", "content": "hi"}])
        assert out.content == "ok"
        assert prov.chat.await_count == 1
