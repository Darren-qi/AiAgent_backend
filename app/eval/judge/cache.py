"""judge 结果缓存：trace 不变不重打（成本 + 稳定性双重手段）。

键 = sha256(session_id + digest + prompt_version)[:16]
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

from app.eval.schemas import JudgeResult

logger = logging.getLogger(__name__)

# app/eval/judge/cache.py → parents[3] = 仓库根
REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CACHE_DIR = REPO_ROOT / "evals" / "cache" / "judge"


def cache_key(session_id: str, digest: str, prompt_version: str) -> str:
    raw = f"{session_id}|{prompt_version}|{digest}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def load(cache_dir: Path, key: str) -> JudgeResult | None:
    path = cache_dir / f"{key}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        result = JudgeResult.model_validate(data)
        result.cached = True
        return result
    except Exception as e:  # noqa: BLE001 - 缓存坏了当未命中
        logger.warning("[eval] judge 缓存损坏 %s: %s", path, e)
        return None


def save(cache_dir: Path, key: str, result: JudgeResult) -> None:
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        path = cache_dir / f"{key}.json"
        # cached 标志不入缓存正文
        data = result.model_dump()
        data["cached"] = False
        path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    except Exception as e:  # noqa: BLE001 - 缓存写失败只降级
        logger.warning("[eval] judge 缓存写入失败（忽略）: %s", e)
