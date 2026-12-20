"""评测 case 文件（YAML）加载与校验。

Schema（version 1）：
    version: 1
    defaults: {mode: replay, thresholds: {}, rubric: {min_avg: 3.0}}
    cases:
      - id: EV-REPLAY-001        # 必填，全文件唯一
        name: ...                # 可选
        mode: replay | run       # 可被 defaults 覆盖
        session_id: xxx          # replay 必填其一（或 task_id）
        task_id: xxx
        task: "..."              # run 必填
        turn: all | last
        thresholds: {...}        # 覆盖默认阈值
        expect: {...}            # 并入 thresholds.hard 的补充断言
        source: TC-xx            # 溯源（回链 TESTCASES.md，不自动解析）
        timeout_s: 420           # run 模式
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator

from app.eval.thresholds import HARD_OPS


class EvalCase(BaseModel):
    """单个评测 case。"""

    id: str
    name: str = ""
    mode: str = "replay"  # replay / run
    session_id: str | None = None
    task_id: str | None = None
    task: str | None = None  # run 模式任务原文
    turn: str = "all"  # all / last
    run_file: str | None = None  # Task 18：replay 固定 JSONL 快照文件名（evals/snapshots/ 下），不指定=find_run_files 最新（旧行为）
    thresholds: dict[str, Any] = Field(default_factory=dict)
    expect: dict[str, Any] = Field(default_factory=dict)
    source: str | None = None
    timeout_s: int = 420
    rubric: dict[str, Any] = Field(default_factory=dict)

    @field_validator("mode")
    @classmethod
    def _check_mode(cls, v: str) -> str:
        if v not in ("replay", "run"):
            raise ValueError(f"mode 必须是 replay/run，得到 {v!r}")
        return v

    @field_validator("turn")
    @classmethod
    def _check_turn(cls, v: str) -> str:
        if v not in ("all", "last"):
            raise ValueError(f"turn 必须是 all/last，得到 {v!r}")
        return v

    def effective_thresholds(self) -> dict[str, Any]:
        """case thresholds + expect 并入 hard（expect 键必须是已知 hard 键）。"""
        merged: dict[str, Any] = {"hard": dict(self.thresholds.get("hard") or {})}
        # 顶层平铺写法：thresholds: {max_prompt_tokens: 40000}
        for k, v in (self.thresholds or {}).items():
            if k in HARD_OPS:
                merged["hard"][k] = v
            elif k == "soft" and isinstance(v, dict):
                merged.setdefault("soft", {}).update(v)
        # expect 补充硬断言
        for k, v in (self.expect or {}).items():
            if k in HARD_OPS:
                merged["hard"][k] = v
        return merged


class CaseFile(BaseModel):
    """一个 case YAML 文件。"""

    version: int = 1
    defaults: dict[str, Any] = Field(default_factory=dict)
    cases: list[EvalCase] = Field(default_factory=list)

    @field_validator("cases")
    @classmethod
    def _check_unique(cls, v: list[EvalCase]) -> list[EvalCase]:
        seen: set[str] = set()
        for c in v:
            if c.id in seen:
                raise ValueError(f"case id 重复: {c.id}")
            seen.add(c.id)
        return v


class CaseFileError(Exception):
    """case 文件解析/校验错误（CLI 退出码 2）。"""


def _apply_defaults(case: dict[str, Any], defaults: dict[str, Any]) -> dict[str, Any]:
    merged = dict(defaults)
    merged.update({k: v for k, v in case.items() if v is not None})
    # thresholds / rubric / expect 做浅合并（case 优先）
    for key in ("thresholds", "rubric", "expect"):
        if key in defaults and key in case and isinstance(defaults[key], dict) and isinstance(case[key], dict):
            merged[key] = {**defaults[key], **case[key]}
    return merged


def load_case_file(path: Path | str) -> CaseFile:
    """加载并校验 case YAML；失败抛 CaseFileError。"""
    p = Path(path)
    if not p.exists():
        raise CaseFileError(f"case 文件不存在: {p}")
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise CaseFileError(f"YAML 解析失败 {p}: {e}") from e
    if not isinstance(raw, dict):
        raise CaseFileError(f"case 文件顶层必须是映射: {p}")

    defaults = raw.get("defaults") or {}
    raw_cases = raw.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise CaseFileError(f"cases 不能为空: {p}")

    resolved = []
    for i, item in enumerate(raw_cases):
        if not isinstance(item, dict):
            raise CaseFileError(f"cases[{i}] 必须是映射")
        resolved.append(_apply_defaults(item, defaults))

    try:
        return CaseFile.model_validate({"version": raw.get("version", 1), "defaults": defaults, "cases": resolved})
    except Exception as e:  # noqa: BLE001 - 统一转 CaseFileError
        raise CaseFileError(f"case 校验失败 {p}: {e}") from e
