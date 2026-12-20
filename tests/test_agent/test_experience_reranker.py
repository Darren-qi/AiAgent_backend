"""B7: ExperienceReranker.filter_by_threshold 语义修复测试。

修复前 bug：`filter_by_threshold` 名为"过滤低分经验"（threshold 是 0~1 分数阈值），
实际比较的是 `exp.success_count >= threshold`（成功次数 vs 分数阈值）——
高成功次数的低分经验会被误保留，零成功次数的高分经验会被误过滤。

修复后：按 `_calculate_score` 的综合分数与 threshold 比较。
"""

from datetime import datetime, timedelta

from app.agent.experience.base import Experience
from app.agent.experience.reranker import ExperienceReranker


def _exp(
    success_count: int,
    days_old: int,
    task_type: str = "deploy",
) -> Experience:
    return Experience(
        id="e1",
        task="t",
        task_type=task_type,
        description="d",
        solution="s",
        steps=[],
        success=True,
        created_at=datetime.now() - timedelta(days=days_old),
        success_count=success_count,
    )


def test_filter_drops_low_score_despite_success_count():
    """低分经验即使成功次数多也应被过滤（bug 下会被误保留）。"""
    reranker = ExperienceReranker()
    # score = 0.5 + min(2*0.1, 0.5) + (-0.1) + 0 = 0.6 < 0.65
    exp = _exp(success_count=2, days_old=200)
    assert reranker.filter_by_threshold([exp], threshold=0.65) == []


def test_filter_keeps_high_score_with_zero_success_count():
    """高分经验即使 success_count=0 也应保留（bug 下会被误过滤）。"""
    reranker = ExperienceReranker()
    # score = 0.5 + 0 + 0.2 + 0 = 0.7 >= 0.3
    exp = _exp(success_count=0, days_old=2)
    assert reranker.filter_by_threshold([exp], threshold=0.3) == [exp]


def test_filter_keeps_high_score():
    """高分经验正常保留。"""
    reranker = ExperienceReranker()
    # score = min(1.0, 0.5 + 0.5 + 0.2 + 0.2) = 1.0 >= 0.9
    exp = _exp(success_count=5, days_old=2, task_type="deploy")
    assert reranker.filter_by_threshold(
        [exp], threshold=0.9, query="q", context={"task_type": "deploy"}
    ) == [exp]


def test_filter_honors_context_type_match():
    """打分口径与 rerank 一致：context.task_type 匹配参与评分。"""
    reranker = ExperienceReranker()
    # 无 type_match: 0.5 + 0.1 + (-0.1) + 0 = 0.5 < 0.6 → 过滤
    # 有 type_match: 0.5 + 0.1 + (-0.1) + 0.2 = 0.7 >= 0.6 → 保留
    exp = _exp(success_count=1, days_old=200, task_type="deploy")
    assert reranker.filter_by_threshold([exp], threshold=0.6) == []
    assert reranker.filter_by_threshold(
        [exp], threshold=0.6, context={"task_type": "deploy"}
    ) == [exp]
