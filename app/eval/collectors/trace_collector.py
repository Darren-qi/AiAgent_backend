"""JSONL run 日志采集（logs/runs/{session_id}_{ts}.jsonl）。

文件结构权威定义见 app/agent/trace.py：
- `llm_call`: {model, provider, latency_ms, prompt_tokens, completion_tokens, cost}
- `tool_call`: {tool, ok, error_code, duration_ms, params:{keys,size}}
- `guard_deny`: {tool, error_code, params}

只读，不写、不改 trace 落盘逻辑。
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

# 与 app/agent/trace.py::configure_run_log 同源定位：app/eval/collectors → parents[3] = 仓库根
REPO_ROOT = Path(__file__).resolve().parents[3]
RUNS_DIR = REPO_ROOT / "logs" / "runs"


def find_run_files(session_id: str, *, runs_dir: Path | None = None) -> list[Path]:
    """按 session_id 找本 session 的全部 turn 日志，按文件名（含时间戳）升序。

    文件名格式（见 trace.py::configure_run_log）：
    `{session_id}_{YYYYMMDD}_{HHMMSS}.jsonl`
    session_id 可含下划线，故用「前缀 `{session_id}_` + 余下部分必须是
    `YYYYMMDD_HHMMSS.jsonl`」判定，避免短 session_id 误匹配长 id 的文件。
    """
    base = runs_dir or RUNS_DIR
    if not base.exists():
        return []
    suffix_re = re.compile(r"^\d{8}_\d{6}\.jsonl$")
    prefix = f"{session_id}_"
    matched: list[Path] = []
    for p in base.glob(f"{session_id}_*.jsonl"):
        if not p.name.startswith(prefix):
            continue
        rest = p.name[len(prefix):]
        if suffix_re.match(rest):
            matched.append(p)
    return sorted(matched, key=lambda x: x.name)


def parse_run_events(paths: list[Path]) -> tuple[list[dict], int]:
    """逐行解析 JSONL，坏行跳过。返回 (events, parse_errors)。"""
    events: list[dict] = []
    errors = 0
    for p in paths:
        try:
            text = p.read_text(encoding="utf-8")
        except OSError as e:
            logger.warning("[eval] 读取 run 日志失败 %s: %s", p, e)
            errors += 1
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    events.append(obj)
                else:
                    errors += 1
            except json.JSONDecodeError:
                errors += 1
    events.sort(key=lambda e: e.get("ts") or 0)
    return events, errors


def split_by_turn(events: list[dict], *, gap_s: float = 120.0) -> list[list[dict]]:
    """按 ts 空档 > gap_s 粗分轮次（turn=last 时只取最后一段）。"""
    if not events:
        return []
    turns: list[list[dict]] = []
    current: list[dict] = [events[0]]
    for ev in events[1:]:
        prev_ts = current[-1].get("ts") or 0
        ts = ev.get("ts") or 0
        if ts - prev_ts > gap_s:
            turns.append(current)
            current = [ev]
        else:
            current.append(ev)
    turns.append(current)
    return turns
