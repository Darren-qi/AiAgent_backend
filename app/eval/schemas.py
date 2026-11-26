"""评测域 pydantic 模型：指标 / 硬判定 / judge 结果 / 合并结论 / 报告。

全部为纯数据结构，JSON 与 Markdown 报告同源渲染自 Report，避免两套口径。
"""

from __future__ import annotations

from pydantic import BaseModel, Field


# ---------------------------------------------------------------- 客观指标


class TaskMetrics(BaseModel):
    """单任务客观指标（M1–M18，见 plan 指标表）。

    数据缺失的指标保持 None——硬阈值评估时跳过不判，
    由 incomplete_data 标记整体数据完整性。
    """

    # Token / 成本（JSONL llm_call 聚合）
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    llm_calls: int | None = None
    cost: float | None = None
    llm_latency_p95_ms: float | None = None

    # 步骤（DB execution_nodes）
    step_total: int | None = None
    step_actions: int | None = None
    iterations: int | None = None
    wall_time_s: float | None = None

    # 工具调用（JSONL tool_call / guard_deny）
    tool_calls: int | None = None
    tool_fails: int | None = None
    tool_failure_rate: float | None = None
    tool_denies: int | None = None
    tool_duration_ms_p95: float | None = None
    tool_duration_ms_max: float | None = None
    guard_deny_rate: float | None = None

    # 循环 / 冗余（DB 指纹分析）
    dup_action_ratio: float | None = None
    max_consecutive_same_action: int | None = None
    result_repeat_ratio: float | None = None

    # 状态
    task_status: str | None = None
    journal_anomalies: int | None = None

    # 数据完整性
    has_jsonl: bool = False
    has_db: bool = False
    parse_errors: int = 0


# ---------------------------------------------------------------- 硬阈值层


class Violation(BaseModel):
    """一条硬阈值违规。"""

    metric: str
    value: float
    limit: float
    op: str = "max"  # max: 实测>limit 违规；min: 实测<limit 违规；req: 必须满足


class HardResult(BaseModel):
    """硬阈值评估结果。"""

    passed: bool = True
    violations: list[Violation] = Field(default_factory=list)
    # soft 预警（只进报告不进门禁）
    warnings: list[str] = Field(default_factory=list)
    # 被跳过（数据缺失）的指标名，供报告标注
    skipped: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------- LLM rubric 层


class JudgeIssue(BaseModel):
    severity: str  # high / medium / low
    dimension: str
    desc: str


class JudgeScores(BaseModel):
    plan_quality: int = Field(ge=1, le=5)
    step_efficiency: int = Field(ge=1, le=5)
    tool_selection: int = Field(ge=1, le=5)
    result_completeness: int = Field(ge=1, le=5)
    error_recovery: int = Field(ge=1, le=5)

    def avg(self) -> float:
        vals = [
            self.plan_quality,
            self.step_efficiency,
            self.tool_selection,
            self.result_completeness,
            self.error_recovery,
        ]
        return round(sum(vals) / len(vals), 2)


class JudgePayload(BaseModel):
    """judge LLM 输出的严格 schema。"""

    scores: JudgeScores
    issues: list[JudgeIssue] = Field(default_factory=list)
    optimization_suggestions: list[str] = Field(default_factory=list)
    rationale: str = ""


class JudgeResult(BaseModel):
    """judge 层评估结果（status 区分 ok/error/skipped）。"""

    status: str = "skipped"  # ok / error / skipped
    model: str | None = None
    scores: JudgeScores | None = None
    score_avg: float | None = None
    rubric_pass: bool | None = None
    issues: list[JudgeIssue] = Field(default_factory=list)
    optimization_suggestions: list[str] = Field(default_factory=list)
    rationale: str = ""
    cached: bool = False
    error: str | None = None
    tokens: dict[str, int] | None = None  # {prompt, completion}


# ---------------------------------------------------------------- 合并结论


class Verdict(BaseModel):
    """两层合并后的最终结论。

    status: pass / fail / pass_unverified
    optimizable: 是否还有优化空间（达标也可能为 true）
    """

    status: str
    optimizable: bool = False
    reasons: list[str] = Field(default_factory=list)
    rubric_min_avg: float = 3.0


# ---------------------------------------------------------------- 单 case 结果


class CaseResult(BaseModel):
    """单个评测 case 的完整结果。"""

    id: str
    name: str = ""
    session_id: str | None = None
    task_id: str | None = None
    mode: str = "replay"
    source: str | None = None
    incomplete_data: bool = False
    task_text: str | None = None
    final_answer: str | None = None
    metrics: TaskMetrics = Field(default_factory=TaskMetrics)
    hard: HardResult = Field(default_factory=HardResult)
    judge: JudgeResult = Field(default_factory=JudgeResult)
    verdict: Verdict | None = None
    # 过程时间线（前 N 步压缩版，供 Markdown 卡片）
    timeline: list[str] = Field(default_factory=list)
    error: str | None = None  # 采集/执行阶段的硬错误（非评分失败）


# ---------------------------------------------------------------- 汇总与报告


class MetricsAgg(BaseModel):
    """批量指标分位汇总。"""

    mean: float | None = None
    p95: float | None = None
    max: float | None = None


class Summary(BaseModel):
    total: int = 0
    passed: int = 0
    failed: int = 0
    pass_unverified: int = 0
    hard_pass_rate: float | None = None
    rubric_pass_rate: float | None = None
    verdict_pass_rate: float | None = None
    optimizable_count: int = 0
    incomplete_data: int = 0
    judge_errors: int = 0
    judge_tokens_total: int = 0
    judge_score_avg: float | None = None
    metrics_agg: dict[str, MetricsAgg] = Field(default_factory=dict)


class ReportMeta(BaseModel):
    generated_at: str
    git_rev: str | None = None
    mode: str = "replay"
    cases_file: str | None = None
    thresholds_file: str | None = None
    judge_enabled: bool = True
    require_judge: bool = False
    base_url: str | None = None
    prompt_version: str = "v1"
    schema_version: int = 1


class Report(BaseModel):
    meta: ReportMeta
    summary: Summary
    cases: list[CaseResult] = Field(default_factory=list)
