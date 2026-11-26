"""硬阈值评估单测：违规 / 跳过 / soft 预警 / 三层合并。"""

from __future__ import annotations

from pathlib import Path

import yaml

from app.eval.schemas import TaskMetrics
from app.eval.thresholds import evaluate_hard, load_thresholds


class TestEvaluateHard:
    def test_all_pass(self):
        m = TaskMetrics(
            prompt_tokens=1000, llm_calls=5, step_actions=3,
            tool_failure_rate=0.0, task_status="completed",
            journal_anomalies=0, has_jsonl=True, has_db=True,
        )
        thr = {"hard": {"max_prompt_tokens": 60000, "max_llm_calls": 40,
                        "max_step_actions": 30, "require_completed": True,
                        "max_journal_anomalies": 0}}
        r = evaluate_hard(m, thr)
        assert r.passed is True
        assert r.violations == []

    def test_violation(self):
        m = TaskMetrics(prompt_tokens=999999, task_status="completed")
        r = evaluate_hard(m, {"hard": {"max_prompt_tokens": 60000}})
        assert r.passed is False
        assert len(r.violations) == 1
        assert r.violations[0].metric == "max_prompt_tokens"
        assert r.violations[0].value == 999999

    def test_missing_metric_skipped(self):
        m = TaskMetrics(prompt_tokens=None, llm_calls=None)
        r = evaluate_hard(m, {"hard": {"max_prompt_tokens": 1, "max_llm_calls": 1}})
        assert r.passed is True  # 全缺失 → 全跳过
        assert set(r.skipped) == {"max_prompt_tokens", "max_llm_calls"}

    def test_require_completed_fail(self):
        m = TaskMetrics(task_status="failed")
        r = evaluate_hard(m, {"hard": {"require_completed": True}})
        assert r.passed is False
        assert r.violations[0].op == "req"

    def test_require_completed_skipped_when_no_status(self):
        m = TaskMetrics(task_status=None)
        r = evaluate_hard(m, {"hard": {"require_completed": True}})
        assert r.passed is True
        assert "require_completed" in r.skipped

    def test_soft_warning_not_blocking(self):
        m = TaskMetrics(llm_calls=30, task_status="completed")
        r = evaluate_hard(m, {"hard": {"require_completed": True},
                              "soft": {"warn_llm_calls": 25}})
        assert r.passed is True
        assert len(r.warnings) == 1
        assert "warn_llm_calls" in r.warnings[0]


class TestLoadThresholds:
    def test_default_file_exists_and_loads(self):
        thr = load_thresholds()
        assert "hard" in thr
        assert thr["hard"]["max_prompt_tokens"] == 60000
        assert thr["hard"]["require_completed"] is True

    def test_override_wins(self, tmp_path: Path):
        default = tmp_path / "default.yaml"
        default.write_text(yaml.safe_dump({"hard": {"max_prompt_tokens": 100}}),
                           encoding="utf-8")
        thr = load_thresholds(default_path=default,
                              override={"hard": {"max_prompt_tokens": 5}})
        assert thr["hard"]["max_prompt_tokens"] == 5

    def test_flat_override_key(self, tmp_path: Path):
        default = tmp_path / "default.yaml"
        default.write_text(yaml.safe_dump({"hard": {"max_prompt_tokens": 100}}),
                           encoding="utf-8")
        # case 平铺写法
        thr = load_thresholds(default_path=default,
                              override={"max_prompt_tokens": 7})
        assert thr["hard"]["max_prompt_tokens"] == 7
