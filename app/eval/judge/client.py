"""judge LLM 调用客户端。

复用 LLMFactory（strategy="cost"，temperature=0），JSON 抽取模式对齐
app/agent/roundcap_judge.py。解析失败自动 retry 1 次（附错误信息），
仍失败 → JudgeResult(status="error")，由 merge 层降级处理。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path

from app.eval.judge import cache as judge_cache
from app.eval.judge.prompt import PROMPT_VERSION, build_messages, build_trace_digest
from app.eval.schemas import CaseResult, JudgeResult, JudgePayload

logger = logging.getLogger(__name__)

_MAX_RETRIES = 1


def parse_judge_response(content: str | None) -> JudgePayload:
    """从 LLM 输出抽取 JSON 并校验 schema。

    合法 → JudgePayload；无 JSON / JSON 非法 / schema 不符 → 抛 ValueError。
    """
    if not content:
        raise ValueError("空响应")
    m = re.search(r"\{[\s\S]*\}", content)
    if not m:
        raise ValueError(f"响应中未找到 JSON: {content[:120]!r}")
    data = json.loads(m.group())  # json.JSONDecodeError 也向上抛
    return JudgePayload.model_validate(data)


async def _call_llm(
    messages: list[dict], model: str | None
) -> tuple[str, dict[str, int] | None, str | None]:
    """调 LLMFactory，返回 (content, tokens, model_name)。"""
    from app.agent.llm.factory import LLMFactory, set_usage_scope

    set_usage_scope("eval_judge")  # 与线上会话账单隔离
    factory = LLMFactory.get_instance()
    resp = await factory.chat(
        messages=messages,
        model=model,
        strategy="cost",
        temperature=0,
        max_tokens=900,
    )
    content = getattr(resp, "content", None) or ""
    tokens = None
    usage = getattr(resp, "usage", None)
    if usage is not None:
        if isinstance(usage, dict):
            tokens = {
                "prompt": int(usage.get("prompt_tokens") or 0),
                "completion": int(usage.get("completion_tokens") or 0),
            }
        else:
            tokens = {
                "prompt": int(getattr(usage, "prompt_tokens", 0) or 0),
                "completion": int(getattr(usage, "completion_tokens", 0) or 0),
            }
    model_name = getattr(resp, "model", None) or model
    return content, tokens, str(model_name) if model_name else None


async def run_judge(
    case: CaseResult,
    *,
    nodes=(),
    events=(),
    cache_dir: Path | None = None,
    model: str | None = None,
    enabled: bool = True,
) -> JudgeResult:
    """对单 case 跑 rubric 评审（含缓存与重试）。"""
    if not enabled:
        return JudgeResult(status="skipped")

    digest = build_trace_digest(case, nodes=nodes, events=events)
    cdir = cache_dir or judge_cache.DEFAULT_CACHE_DIR
    key = judge_cache.cache_key(case.session_id or case.id, digest, PROMPT_VERSION)

    hit = judge_cache.load(cdir, key)
    if hit is not None:
        logger.info("[eval] judge 缓存命中 case=%s", case.id)
        return hit

    messages = build_messages(case, digest)
    last_err: str | None = None
    for attempt in range(1 + _MAX_RETRIES):
        try:
            result = await _call_llm(messages, model)
            content, tokens, model_name = result
            payload = parse_judge_response(content)
            avg = payload.scores.avg()
            jr = JudgeResult(
                status="ok",
                model=model_name,
                scores=payload.scores,
                score_avg=avg,
                issues=payload.issues,
                optimization_suggestions=payload.optimization_suggestions,
                rationale=payload.rationale,
                tokens=tokens,
            )
            # rubric_pass 由 merge 层统一算（需 min_avg），这里不预判
            judge_cache.save(cdir, key, jr)
            return jr
        except Exception as e:  # noqa: BLE001 - judge 失败降级不阻塞
            last_err = str(e)
            logger.warning(
                "[eval] judge 第 %d 次失败 case=%s: %s", attempt + 1, case.id, e
            )
            if attempt < _MAX_RETRIES:
                # 附上错误信息让模型自我纠正
                messages = messages + [
                    {"role": "assistant", "content": f"(上次输出无效: {e})"},
                    {"role": "user", "content": "请重新只输出符合 schema 的 JSON。"},
                ]
                await asyncio.sleep(0.5)

    return JudgeResult(status="error", error=last_err or "unknown")
