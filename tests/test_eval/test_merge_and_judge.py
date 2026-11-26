"""merge_verdict 真值表 + parse_judge_response 三分支 + case 加载校验。"""

from __future__ import annotations

import pytest

from app.eval.cases import CaseFileError, EvalCase, load_case_file
from app.eval.judge.client import parse_judge_response
from app.eval.merge import merge_verdict
from app.eval.schemas import (
    HardResult,
    JudgeIssue,
    JudgePayload,
    JudgeResult,
    JudgeScores,
    Violation,
)


def _hard(passed: bool = True, violations: list | None = None) -> HardResult:
    return HardResult(passed=passed, violations=violations or [])


def _judge_ok(avg: float = 4.0, suggestions: list | None = None,
              issues: list | None = None) -> JudgeResult:
    return JudgeResult(
        status="ok",
        score_avg=avg,
        issues=issues or [],
        optimization_suggestions=suggestions or [],
    )


class TestMergeVerdict:
    def test_pass(self):
        v = merge_verdict(_hard(), _judge_ok(4.0))
        assert v.status == "pass"
        assert v.reasons == []

    def test_hard_fail(self):
        v = merge_verdict(
            _hard(False, [Violation(metric="max_prompt_tokens", value=9, limit=1,
                                    op="max")]),
            _judge_ok(4.0),
        )
        assert v.status == "fail"
        assert any("max_prompt_tokens" in r for r in v.reasons)
        # token 违规属可调优类
        assert v.optimizable is True

    def test_rubric_low_score_fail(self):
        v = merge_verdict(_hard(), _judge_ok(2.0), rubric_min_avg=3.0)
        assert v.status == "fail"
        assert any("均分" in r for r in v.reasons)
        # 无 hard 违规、无 suggestions → 不可调优（是质量问题不是调参问题）
        assert v.optimizable is False

    def test_high_issue_fail_even_if_avg_ok(self):
        issues = [JudgeIssue(severity="high", dimension="tool_selection", desc="用错工具")]
        v = merge_verdict(_hard(), _judge_ok(4.5, issues=issues))
        assert v.status == "fail"
        assert any("高严重度" in r for r in v.reasons)

    def test_judge_skipped_unverified(self):
        v = merge_verdict(_hard(), JudgeResult(status="skipped"))
        assert v.status == "pass_unverified"
        assert v.optimizable is False

    def test_judge_skipped_require_judge_fail(self):
        v = merge_verdict(_hard(), JudgeResult(status="skipped"), require_judge=True)
        assert v.status == "fail"
        assert any("judge_unavailable" in r for r in v.reasons)

    def test_judge_error_degrades(self):
        v = merge_verdict(_hard(), JudgeResult(status="error", error="boom"))
        assert v.status == "pass_unverified"
        assert any("judge 执行失败" in r for r in v.reasons)

    def test_suggestions_make_optimizable(self):
        v = merge_verdict(_hard(), _judge_ok(4.0, suggestions=["减少重复 read"]))
        assert v.status == "pass"
        assert v.optimizable is True

    def test_soft_warnings_optimizable_on_pass(self):
        v = merge_verdict(_hard(), JudgeResult(status="skipped"),
                          has_soft_warnings=True)
        assert v.status == "pass_unverified"
        assert v.optimizable is True

    def test_require_completed_fail_not_tunable(self):
        v = merge_verdict(
            _hard(False, [Violation(metric="require_completed", value=0, limit=1,
                                    op="req")]),
            JudgeResult(status="skipped"),
        )
        assert v.status == "fail"
        assert v.optimizable is False  # 正确性失败不是「可调优」


class TestParseJudgeResponse:
    def _payload_json(self) -> str:
        return (
            '{"scores": {"plan_quality": 4, "step_efficiency": 3, '
            '"tool_selection": 5, "result_completeness": 4, "error_recovery": 4}, '
            '"issues": [], "optimization_suggestions": ["x"], "rationale": "ok"}'
        )

    def test_valid_json(self):
        p = parse_judge_response(self._payload_json())
        assert isinstance(p, JudgePayload)
        assert p.scores.avg() == 4.0

    def test_json_wrapped_in_text(self):
        p = parse_judge_response(f"好的，评审如下：{self._payload_json()} 完毕")
        assert p.scores.plan_quality == 4

    def test_no_json_raises(self):
        with pytest.raises(ValueError):
            parse_judge_response("没有 JSON 的纯文本")

    def test_invalid_json_raises(self):
        with pytest.raises(Exception):
            parse_judge_response("{broken json")

    def test_schema_violation_raises(self):
        with pytest.raises(Exception):
            parse_judge_response('{"scores": {"plan_quality": 9}}')

    def test_empty_raises(self):
        with pytest.raises(ValueError):
            parse_judge_response(None)


class TestJudgeScores:
    def test_avg(self):
        s = JudgeScores(plan_quality=5, step_efficiency=4, tool_selection=3,
                        result_completeness=4, error_recovery=5)
        assert s.avg() == 4.2

    def test_bounds(self):
        with pytest.raises(Exception):
            JudgeScores(plan_quality=6, step_efficiency=4, tool_selection=3,
                        result_completeness=4, error_recovery=5)


class TestCaseLoading:
    def test_load_smoke_yaml(self):
        cf = load_case_file("evals/cases/smoke.yaml")
        assert len(cf.cases) >= 3
        ids = [c.id for c in cf.cases]
        assert len(ids) == len(set(ids))
        assert cf.cases[0].mode == "replay"

    def test_missing_file(self):
        with pytest.raises(CaseFileError):
            load_case_file("evals/cases/nope.yaml")

    def test_expect_merges_into_hard(self):
        c = EvalCase(id="X", expect={"require_completed": True},
                     thresholds={"max_prompt_tokens": 5})
        eff = c.effective_thresholds()
        assert eff["hard"]["require_completed"] is True
        assert eff["hard"]["max_prompt_tokens"] == 5

    def test_bad_mode_rejected(self):
        with pytest.raises(Exception):
            EvalCase(id="X", mode="banana")
