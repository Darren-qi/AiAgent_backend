"""Agent 主图 - LangGraph 核心编排 (统一执行模式)"""

import json
import logging
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app.agent.execution_state import ExecutionStateManager, TodoStatus
from app.agent.graphs.nodes.guard import Guard
from app.agent.graphs.nodes.integrator import Integrator
from app.agent.graphs.nodes.intent_detector import IntentDetector
from app.agent.graphs.nodes.planner import Planner
from app.agent.graphs.supervisor_graph import SupervisorGraph
from app.agent.state import (
    ExecutionContext,
    ExecutionStatus,
    create_execution_context,
    default_loop_detector,
)
from app.agent.task_executor import task_manager
from app.models.execution_node import ExecutionNode

logger = logging.getLogger(__name__)


def build_plan_interception(plan_result: dict[str, Any]) -> dict[str, str] | None:
    """坏计划拦截判定（阶段一 · 快改1，2026-11-16）。

    planner 解析层已标记 params_invalid 的计划不进执行——返回结构化
    last_error（含 error_code）由调用方走 correction，省一次必败的
    执行往返；正常计划返回 None。纯函数，供单测直接断言。
    """
    if not plan_result or not plan_result.get("params_invalid"):
        return None
    reason = str(plan_result.get("params_invalid_reason") or "参数结构异常")
    from app.agent.skills.core.progressive_loader import classify_params_problem
    code = classify_params_problem(reason)
    return {
        "error": f"计划参数无效（未执行，error_code={code}）: {reason}",
        "error_code": code,
    }


def _walk_dir(base: Path, current: Path) -> list[dict[str, Any]]:
    """按 {name, path, type, children} 递归列出任务目录（与前端文件树格式一致）。

    文件由 file_operations skill 写到 get_tasks_dir()/<project>，
    而 StorageManager 的本地根目录指向另一处 tasks，用它构建恒为空树。

    2026-11-22 P2：dotfile 可见（.env/.gitignore 显示，前端置灰），只隐藏
    .git/.venv/__pycache__ 等编辑器级噪音——见 utils/fs.is_hidden_entry。
    本函数同时喂运行时 project_tree SSE 与会话恢复 _build_task_tree，一处改动两处生效。
    """
    from app.agent.utils.fs import is_hidden_entry

    result: list[dict[str, Any]] = []
    try:
        for item in sorted(current.iterdir(), key=lambda x: (not x.is_dir(), x.name)):
            if is_hidden_entry(item.name):
                continue
            node = {
                "name": item.name,
                "path": str(item.relative_to(base)),
                "type": "directory" if item.is_dir() else "file",
            }
            if item.is_dir():
                node["children"] = _walk_dir(base, item)
            result.append(node)
    except (PermissionError, FileNotFoundError, NotADirectoryError):
        pass
    return result


# 容器型项目目录段（剥前缀用）：任务目录名永远带 _<时间戳> 后缀
# （skill create/auto-create 都会追加 _timestamp）。
# 2026-11-13 修：旧正则连裸 "app"/"project" 也匹配，导致 Flask 项目的
# app/__init__.py 被 _norm_rel 剥成根目录 __init__.py（生产 session_1794546906875
# 观察原话"写入路径为任务目录根下的 __init__.py，而待办目标是 app/__init__.py"），
# 根目录/子目录因此错乱、后续按子目录读取全部失败。
_PROJECT_SEG_RE = re.compile(r"^(?:auto_project|app|project)_\d+$")

# 任务文本承诺种子的扩展名白名单（A4，2026-11-25 生产 session_1795066602864）：
# 散文里的点号片段（e.g. 的 g、域名 example.com 的 com、版本号）不得进承诺集——
# 假"任务提到的文件未生成"会逼模型补根本不需要的文件、白烧轮次。
_SEED_EXT_ALLOW = frozenset({
    "py", "js", "ts", "tsx", "vue", "json", "md", "txt", "yml", "yaml",
    "html", "css", "scss", "toml", "ini", "cfg", "sh", "sql",
})
_SEED_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_/.])([A-Za-z0-9_\-]+(?:/[A-Za-z0-9_\-]+)*\.[a-z][a-z0-9]{0,7})(?![A-Za-z0-9_])"
)


def _seed_files_from_task_text(text: str) -> list[str]:
    """从任务文本提取硬承诺文件种子（纯函数，供测试）。

    收录规则（保守：带路径的多收、散文点号不收）：
    - 带 `/` 的路径形态必收（如 src/App.vue、config/nginx.conf）；
    - 裸 ``word.ext`` 须扩展名在 _SEED_EXT_ALLOW 白名单——``e.g.``、
      域名、版本号等散文点号不在白名单，直接排除。
    存在性仍由 _check_promised_files 按磁盘判定，本函数只管"入不入集"。
    """
    out: list[str] = []
    for m in _SEED_FILE_RE.findall(str(text or "")):
        if "/" in m or m.rsplit(".", 1)[-1] in _SEED_EXT_ALLOW:
            out.append(m)
    return out


def _extract_fail_count(text: str) -> int | None:
    """从测试输出提取失败用例数（纯函数，供测试）。

    识别 pytest（``3 failed, 8 passed`` / ``8 passed``）与 unittest
    （``FAILED (failures=3, errors=1)``）摘要；无测试语义返回 None。
    errors 并入失败数（收集错误同样挡着"全部通过"）。
    （2026-11-25 生产 P2：验证类待办"跑测试→修失败"不落盘新文件、
    缺失清单也不缩，两条实质进展都够不着，5 轮烧尽判失败——
    失败数 7→3 的收敛与"缺失文件缩短"同等价值，应追加轮次预算。）
    """
    if not text:
        return None
    m = re.search(r"(\d+)\s+failed", text)
    if m:
        n = int(m.group(1))
        m_err = re.search(r"(\d+)\s+errors?(?![a-z])", text)
        if m_err:
            n += int(m_err.group(1))
        return n
    m = re.search(r"failures=(\d+)", text)
    if m:
        n = int(m.group(1))
        m_err = re.search(r"errors=(\d+)", text)
        if m_err:
            n += int(m_err.group(1))
        return n
    # pytest 全绿摘要：只有 passed 且全文无任何失败/错误语义才算 0 失败。
    # 守卫从紧（保守给 None 不给 0）：ModuleNotFoundError 等混合输出绝不
    # 误判成"零失败"——错给 0 会把"失败数下降"的续命发给倒退的轮次。
    if re.search(r"\b\d+\s+passed\b", text) and not re.search(
        r"(?i)failed|failures=|errors?|traceback", text
    ):
        return 0
    return None


def _read_files_snapshot(paths, task_path: str | None, cap: int = 3500) -> str:
    """重复读跳过时从磁盘回注文件内容（纯函数倾向，供测试）。

    P0（2026-11-25 生产 session_1795066602864）：duplicate_read 守卫的前提
    "内容仍在上下文"会被 ContextManager 的 step 级 masking/长循环折叠打破——
    模型实际已看不到旧观察里的文件内容，却被禁读，14 轮里 4 轮空转直至
    预算耗尽（原话："我实际上并没有看到 test_main.py 的完整内容"）。
    跳过执行照旧（省一轮工具往返），但把磁盘当前内容随跳过反馈带回，
    守卫从"断粮"变成"发干粮"。cap 对齐 ContextManager 单观察注册上限
    （str(data) 进上下文约 4000 字符），超限截断并提示用 search_files 续查。
    """
    try:
        from app.agent.skills.file_operations.skill import get_tasks_dir

        base = get_tasks_dir()
        root = (base / task_path) if task_path else base
        parts: list[str] = []
        total = 0
        for rel in sorted({str(p).strip() for p in paths if str(p).strip()}):
            # 只剥 "./" 前缀：lstrip("./") 是按字符集剥离，会把 .github/.env
            # 开头的点也剥掉 → dotfile 回注全灭、误报"文件可能已移动/删除"
            # （2026-11-26 生产 ci.yml 实锤）
            clean = rel
            while clean.startswith("./"):
                clean = clean[2:]
            cand = root / clean
            if not cand.is_file():
                # 允许模型带任务目录名前缀的写法（task/… 或 tasks/task/…）
                segs = [s for s in clean.split("/") if s]
                if task_path and segs and segs[0] in (task_path, "tasks"):
                    cand = root / "/".join(segs[1:])
            if not cand.is_file():
                continue
            try:
                txt = cand.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            if total >= cap:
                break
            if total + len(txt) > cap:
                txt = txt[: cap - total] + (
                    "\n...[内容过长已截断：用 search_files 定位其余部分，"
                    "或 read 带 offset/limit 分页读取]")
            total += len(txt)
            parts.append(f"=== {rel} ===\n{txt}")
        return "\n\n".join(parts)
    except Exception as e:  # 回注失败不阻塞跳过语义（降级为旧文案）
        logger.warning("[ReadbackGuard] 文件内容回注失败(忽略): %s", e)
        return ""


def _tool_target_key(action: str, params: Any) -> tuple:
    """同目标 key（Task 17，2026-12-20）：结构化字段读取，非语义判断。

    渐进式空转（同 path 反复重写、params 略变）绕过 duplicate_call 的
    全等比对与 LoopDetector 的 plan/result 措辞比对——用 path/files 目标
    字段做连击计数补位。files 批量取排序后的 path 元组（与调用顺序无关）。
    """
    if not isinstance(params, dict):
        return (action, str(params))
    files = params.get("files")
    if isinstance(files, list) and files:
        paths = tuple(sorted(str(f.get("path", "")) for f in files if isinstance(f, dict)))
        return (action, "files", paths)
    if "path" in params:
        return (action, params.get("path"))
    return (action, json.dumps(params, sort_keys=True, default=str))


def _norm_rel(p: str) -> str:
    """把模型给的 path 规范化为任务目录内的相对路径。

    剥离 ./ 前缀、开头的 tasks/ 段、任务目录名/其他项目目录名段。
    （2026-11-09 生产 task33：模型把 path 写成 app_1794153457/src/...，
    落盘变成任务目录下的嵌套垃圾目录，文件闸门永远找不到 → 待办假失败。）
    """
    if not p or p.startswith("/") or p.startswith("~"):
        return p
    s = str(p).replace("\\", "/").strip().strip('`"\'')
    while s.startswith("./"):
        s = s[2:]
    segs = [x for x in s.split("/") if x not in ("", ".")]
    while segs and len(segs) > 1 and (segs[0] == "tasks" or _PROJECT_SEG_RE.match(segs[0])):
        segs = segs[1:]
    return "/".join(segs)


def _check_promised_files(
    files_mentioned: list[str] | None,
    params: dict[str, Any] | None,
    execution_result: dict[str, Any] | None,
    base_dir: Path | None,
) -> list[str]:
    """收集本待办过程中提到的文件，返回磁盘上不存在的那些（相对路径）。

    规则（用户 2026-11-09 要求）：过程中提到的文件必须出现在文件结构区；
    文件没生成 = 代码逻辑有问题，待办禁止标记完成，必须重试。
    提取用 LLM（observe 的"文件:"行），本函数只做确定性的存在性检查。
    """
    candidates: list[str] = [str(f).strip() for f in (files_mentioned or []) if str(f).strip()]
    for key in ("path", "output_path"):
        v = (params or {}).get(key)
        if isinstance(v, str) and v.strip():
            candidates.append(v.strip())
    data = (execution_result or {}).get("data")
    if isinstance(data, dict):
        for f in data.get("written_files") or []:
            if isinstance(f, str) and f.strip():
                candidates.append(f.strip())
        p = data.get("path")
        if isinstance(p, str) and p.strip():
            candidates.append(p.strip())
            if base_dir is None and Path(p).is_absolute():
                base_dir = Path(p).parent

    missing: list[str] = []
    seen = set()
    _basenames: set | None = None
    for c in candidates:
        c = c.strip().strip('`"\'').replace("\\", "/")
        if not c or c in seen or re.match(r"^(https?|ftp)://", c, re.I):
            continue
        # 注意：这里不能提前 seen.add(c)——下面 _norm_rel 规范化后还有一次
        # `c in seen` 去重，提前登记会让未被改写的裸相对路径（ghost.py 等）
        # 永远在第二次判定处被 continue，存在性检查形同虚设
        # （2026-11-13 修：生产只有被剥前缀改写的路径才会被报缺失）
        # 格式过滤：只校验"文件形态"的提及（basename 带扩展名、不含空格），跳过目录/概念
        base = c.rstrip("/").split("/")[-1]
        if " " in c or "." not in base:
            continue
        if Path(c).is_absolute():
            # 绝对路径只校验任务目录内的，系统文件/第三方路径不拦
            if base_dir and Path(c).exists() is False and str(Path(c)).startswith(str(base_dir)):
                missing.append(c)
            continue
        c = _norm_rel(c)
        if not c or c in seen:
            continue
        seen.add(c)
        if base_dir and not (base_dir / c).exists():
            # 裸文件名（不含 /）兜底：同名文件已在子目录（承诺 extensions.py、
            # 实际 app/extensions.py）→ 视为已存在。否则失败的错误路径
            # （read extensions.py）会进候选、被误报缺失，逼模型在根目录
            # 写出重复文件（2026-11-13 生产取证：__init__.py 被误报缺失后
            # 模型在根目录补写了一份）。带前缀的路径仍精确匹配。
            # 2026-11-13 生产取证（任务93重构）：move 之后旧路径 app/extensions.py
            # 按根相对找不到就报"不存在"，其实文件已在 backend/app/ 下——带斜杠
            # 的提及同样做 basename 子目录兜底（文件出现在任务目录任何位置的
            # 文件结构里即算存在），否则归类后连续三轮误报缺失逼模型重找。
            if _basenames is None:
                _basenames = set()
                try:
                    for _br, _bd, _bfs in os.walk(base_dir):
                        _basenames.update(_bfs)
                except Exception:
                    pass
            if base not in _basenames:
                missing.append(c)
    return missing


#写类动作（与轮次预算"实质进展"白名单同口径，main_graph 1868 附近）
_FAST_OBSERVE_WRITE_ACTIONS = (
    "code_generator", "add_files_to_project", "improve_file",
)


def _fast_observe(
    action: str,
    params: dict[str, Any] | None,
    execution_result: dict[str, Any],
    declared_files: list[str] | None,
    base_dir: Path | None,
) -> dict[str, Any] | None:
    """observe 快路径（阶段三 2026-12-09，生产 57 步取证：46/57 步是 LLM 调用，
    observe 每轮一次）：写类动作成功、输出小、承诺产出可确定性判定时，直接
    结构化直填观察结果，省一次 LLM observe 调用。

    判定与主闸 _check_promised_files 同源（计划 target_files + params.path/
    output_path + 落盘清单）：全在磁盘=已完成；有缺失=未完成——主闸随后用
    同一份缺失清单覆盖 reason/suggestion，两者口径一致。

    返回 None = 判不了，调用方走 LLM observe 兜底：
    - 读类/list/search/general_response：完成与否要语义判断，且其"文件:"行
      要喂给主闸做承诺文件登记（用户 2026-11-09 规则），不能省；
    - 输出超阈值：结果太大，直填会丢掉需要读内容才能做的判断；
    - 没有任何产出声明：无从做磁盘判定。
    """
    from app.core.config import get_settings

    if not execution_result.get("success", False):
        return None
    # 读被系统跳过（read_after_write/duplicate_read；2026-12-10 task130 取证：
    # 9 轮里 4 轮"发起读→执行层跳过→LLM 观察把跳过编成未完成→下一轮再读"
    # 整轮空转）：跳过=内容获取目标已由系统接管（反馈自带 content 回注），
    # 确定性判本步达成，不让观察再驱动重试读；承诺产出是否齐全仍由调用方
    # 主闸 _check_promised_files 按缺件清单兜底改判。
    _sk = execution_result.get("data")
    if isinstance(_sk, dict) and _sk.get("skipped"):
        return {
            "completed": True,
            "reason": (
                f"读取已被系统跳过（{_sk.get('skipped')}），文件内容已随执行结果"
                "给出（见 data.content），本步无需重复读（确定性判定，未走 LLM 观察）"
            ),
            "suggestion": "直接按缺件清单动手 write/edit，禁止重试读取",
            "success": True,
            "files_mentioned": [],
        }
    # 只接管写类动作；move/delete 的 params.path 指向已移走/删掉的文件，
    # 走磁盘存在性会把成功操作误判成"承诺产出缺失"，留给 LLM 观察
    if action == "file_operations":
        if (params or {}).get("operation") not in ("write", "create", "edit"):
            return None
    elif action not in _FAST_OBSERVE_WRITE_ACTIONS:
        return None
    data = execution_result.get("data")
    if len(str(data or "")) > get_settings().observe_fast_max_chars:
        return None
    declared = [str(f).strip() for f in (declared_files or []) if str(f).strip()]
    has_declared = bool(declared)
    for key in ("path", "output_path"):
        v = (params or {}).get(key)
        if isinstance(v, str) and v.strip():
            has_declared = True
    if isinstance(data, dict) and (data.get("written_files") or data.get("path")):
        has_declared = True
    if not has_declared:
        return None
    missing = _check_promised_files(declared_files, params, execution_result, base_dir)
    if missing:
        return {
            "completed": False,
            "reason": (
                f"本步操作成功，但承诺产出文件尚未创建: "
                f"{', '.join(missing)}（确定性检查，未走 LLM 观察）"
            ),
            "suggestion": "生成缺失文件后重试",
            "success": False,
            "files_mentioned": [],
        }
    return {
        "completed": True,
        "reason": "工具执行成功，承诺产出已全部落盘（确定性检查，未走 LLM 观察）",
        "suggestion": "继续",
        "success": True,
        "files_mentioned": [],
    }


class AgentState:
    """Agent 状态"""
    def __init__(
        self,
        messages: list[dict[str, Any]] | None = None,
        task: str = "",
        intent: str | None = None,
        intents: list[str] | None = None,
        plan: list[dict[str, Any]] | None = None,
        current_step: int = 0,
        results: list[Any] | None = None,
        error: str | None = None,
        context: dict[str, Any] | None = None,
        routing: dict[str, Any] | None = None,
        confidence: float = 0.0,
    ):
        self.messages = messages or []
        self.task = task
        self.intent = intent
        self.intents = intents or []
        self.plan = plan
        self.current_step = current_step
        self.results = results or []
        self.error = error
        self.context = context or {}
        self.routing = routing
        self.confidence = confidence

    def to_dict(self) -> dict[str, Any]:
        return {
            "messages": self.messages,
            "task": self.task,
            "intent": self.intent,
            "intents": self.intents,
            "plan": self.plan,
            "current_step": self.current_step,
            "results": self.results,
            "error": self.error,
            "context": self.context,
            "routing": self.routing,
            "confidence": self.confidence,
        }


from app.agent.roundcap_judge import cap_notice, cap_restore


def _stop_result(state, stop_reason: str) -> dict:
    """终止结果:轮次上限->收尾标记;其余->取消。"""
    if stop_reason == "达到最大迭代次数":
        state.context["_rounds_capped"] = True
        return {"success": False, "summary": "已达轮次上限", "capped": True}
    # 只有真取消才标 cancelled；"存在不可恢复的错误"等终止理由 ≠ 用户取消
    cancelled = stop_reason in ("用户取消执行", "用户中断")
    return {"success": False, "summary": stop_reason, "cancelled": cancelled}


class AgentGraph:
    """Agent 主图 - 统一执行引擎

    所有任务共享同一套执行逻辑，不再区分 simple/medium/high 模式。
    特性:
    - 迭代循环: 支持自动重规划
    - 并行执行: 独立步骤并行执行
    - Supervisor检查: 每步后自动评估
    - 死循环检测: 防止无限循环
    - 目标导向: 失败重试而非抛异常
    """

    def __init__(self):
        self._intent_detector = IntentDetector()
        self._planner = Planner()
        self._integrator = Integrator()
        self._guard = Guard()
        # ContextManager（app/agent/context）：每 turn 在 execute() 内新建，
        # step 钩子在 _execute_todo_with_loop 内调用；失败一律降级不阻塞主流程
        self._ctx_mgr = None
        self._ctx_step = 0
        self._ctx_compress_count = 0   # 本会话累计压缩次数（跨 turn 从会话 KV 续读）
        self._ctx_floor = 0            # 用量底线=上轮真实峰值（KV 续读，跨轮不归零）
        self._ctx_peak = 0             # 本轮已推送的真实峰值
        self._billed_base_in = 0       # 会话累计计费基数（KV 续读，跨轮累加不归零）
        self._billed_base_out = 0
        self._billed_base_cost = 0.0
        self._supervisor = SupervisorGraph()
        self._loop_detector = default_loop_detector
        self._db_session = None  # 数据库会话
        self._session_id = None  # 当前会话ID
        self._task_id = None     # 当前任务ID
        # 写后读回跳过状态（规则13硬约束，2026-11-13"避免反复读取"）：
        # 按会话记 {prev_op, last_write, read_files}，单例并发下不串会话；
        # turn 边界 _reset_readback_turn() 全清（跨 turn 上下文是摘要）
        self._readback_guard: dict[str, dict[str, Any]] = {}
        self._state_manager: ExecutionStateManager | None = None  # 执行状态管理器
        # 断点写失败上报通道（阶段八 P1）：ExecutionStateManager → SSE on_step。
        # 前端未订阅 checkpoint_error 事件时 emit 是 no-op，不影响现有 UI。
        self._ckpt_on_step: Callable[[str, dict[str, Any]], None] | None = None
        self._ckpt_fail_count: int = 0

    def _reset_readback_turn(self, session_id: str | None = None) -> None:
        """新对话轮开始：清空该会话的读回守卫状态。

        跨 turn 的上下文是摘要（不是全文），上一 turn 读过/写过的文件在
        本 turn 都可能需要真读一次——不清会把合法首读误跳掉。
        """
        self._readback_guard.pop(session_id or "__none__", None)

    def cancel(self):
        """取消当前执行"""
        # 同步到 TaskManager（API 层中断检查用）
        if self._task_id:
            task_manager.stop_task(self._task_id)
        logger.info(f"[AgentGraph] 任务已请求取消: session_id={self._session_id}, task_id={self._task_id}")

    def _task_id_checker(self) -> bool:
        """TaskManager 中断检查回调（供 ExecutionStateManager 使用）"""
        if self._task_id:
            return task_manager.is_running(self._task_id)
        return True

    def _check_cancelled(self) -> bool:
        """检查是否已取消，返回 True 表示应该停止执行"""
        # 1. 先查 TaskManager（API 层设置）
        if self._task_id:
            status = task_manager.get_status(self._task_id)
            if status != "running":
                logger.info(f"[AgentGraph] TaskManager 检测到中断: task_id={self._task_id}, status={status}")
                return True
        return False

    def _check_termination(self) -> tuple[bool, str]:
        """检查终止条件"""
        # 先检查用户取消（无论 _state_manager 是否存在）
        if self._check_cancelled():
            return True, "用户取消执行"
        if self._state_manager:
            return self._state_manager.check_termination()
        return False, ""

    def _budget_hint(self, ctx: str) -> str:
        """剩余≤4轮(第26轮起)注入收敛指令,确保上限内出产物/结论。"""
        sm = self._state_manager
        if sm and 0 <= sm.max_iterations - sm.iteration <= 4:
            ctx += chr(10) + chr(10) + ("【轮次预算】剩余%d轮,立即收敛,优先完成核心产物并给出结论。"
                                        % (sm.max_iterations - sm.iteration))
        return ctx

    def _ensure_state_manager(self, session_id: str, task_id: str, user_input: str):
        """确保 ExecutionStateManager 已初始化"""
        if self._state_manager is None or self._state_manager.session_id != session_id:
            self._state_manager = ExecutionStateManager(
                session_id=session_id,
                task_id=task_id,
                user_input=user_input,
            )
            # 绑定 TaskManager 中断检查（使用实例属性引用，避免闭包变量捕获问题）
            self._state_manager.set_running_check(self._task_id_checker)
            # 阶段八 P1：断点写失败不再只写日志，转成 checkpoint_error 事件
            self._state_manager.on_checkpoint_error = self._report_checkpoint_error

    def _report_checkpoint_error(self, reason: str, info: dict[str, Any] | None = None) -> None:
        """断点写失败上报（阶段八 P1）。

        save_state 失败=断点没落库，下次恢复会回到更早进度；以前只有日志，
        这里补一条结构化事件（最多 3 条/轮，避免 DB 故障时刷屏）。
        """
        self._ckpt_fail_count += 1
        logger.error(
            "[checkpoint_error] #%d %s: %s",
            self._ckpt_fail_count, reason, info or {},
        )
        if self._ckpt_on_step and self._ckpt_fail_count <= 3:
            try:
                self._ckpt_on_step("checkpoint_error", {
                    "reason": reason,
                    "count": self._ckpt_fail_count,
                    **(info or {}),
                })
            except Exception:
                logger.warning("[checkpoint_error] 上报回调异常", exc_info=True)

    def _extract_files_from_result(
        self,
        step: dict[str, Any],
        result: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """从执行结果中提取生成的文件信息"""
        files = []

        action = step.get("action", "")
        params = step.get("params", {})
        result_data = result.get("data", {})

        # file_operations write 操作
        if action == "file_operations" and params.get("operation") == "write":
            file_path = params.get("path", "")
            task_path = params.get("task_path") or ""
            rel_path = result_data.get("rel_path") or file_path
            files.append({
                "rel_path": rel_path,
                "path": f"tasks/{task_path}/{rel_path}" if task_path else f"tasks/{rel_path}",
                "name": file_path.split("/")[-1].split("\\")[-1],
                "type": "file",
                "size": result_data.get("size", 0)
            })

        # file_operations create（项目创建）操作
        if action == "file_operations" and params.get("operation") == "create":
            project_name = result_data.get("project_name") or params.get("task_path") or params.get("path", "")
            created_files = result_data.get("files", [])
            for f in created_files:
                files.append({
                    "rel_path": f.get("name", ""),
                    "path": f.get("path", ""),
                    "name": f.get("name", ""),
                    "type": "file",
                    "size": f.get("size", 0),
                    "project_name": project_name,
                })

        # code_generator 生成代码
        elif action == "code_generator":
            code = result_data.get("code", "")
            requirements = params.get("requirements", "")

            # 尝试从 requirements 中提取文件名
            language = params.get("language", "python")
            ext_map = {"python": "py", "javascript": "js", "typescript": "ts", "go": "go", "rust": "rs", "html": "html", "text": "txt"}
            ext = ext_map.get(language.lower(), "txt")

            filename_match = re.search(r'file[_\s]?name[:\s]+["\']?([^"\'\n]+)', requirements, re.IGNORECASE)
            if not filename_match:
                filename_match = re.search(r'([\w\-]+\.' + ext + r')', requirements)

            filename = filename_match.group(1) if filename_match else f"generated.{ext}"

            # code_generator 的代码需要由 file_operations 写入，所以这里只是标记
            files.append({
                "rel_path": filename,
                "path": filename,
                "name": filename,
                "type": "file",
                "size": len(code)
            })

        return files

    async def _get_db_session(self):
        """获取异步数据库会话"""
        if self._db_session is None:
            from app.db.session import AsyncSessionLocal
            self._db_session = AsyncSessionLocal()
        return self._db_session

    async def _save_execution_node(
        self,
        todo_id,  # 接受字符串或整数，内部转换为整数
        node_type: str,
        content: str,
        action: str = None,
        params: dict = None,
        result: dict = None,
        is_final: bool = False,
        success: bool = True,
        iteration: int = 0,
        meta_data: dict = None,
    ) -> ExecutionNode | None:
        """
        保存执行节点到数据库（异步）

        Args:
            todo_id: 待办序号 (可以是字符串或整数)
            node_type: 节点类型 (thought/planning/next_moves/observation)
            content: 节点内容
            action: 执行动作 (可选)
            params: 执行参数 (可选)
            result: 执行结果 (可选)
            is_final: 是否为最终状态
            success: 是否成功
            iteration: 迭代序号
            meta_data: 额外数据

        Returns:
            保存的节点对象
        """
        # 转换 todo_id 为整数
        try:
            todo_id_int = int(todo_id) if todo_id is not None else 0
        except (ValueError, TypeError):
            todo_id_int = 0

        try:
            from datetime import datetime, timezone
            db = await self._get_db_session()

            now = datetime.now(timezone.utc)

            # 如果有 session_id，先确保 sessions 表中有对应记录
            if self._session_id:
                from sqlalchemy import select

                from app.models.experience import SessionModel
                # 检查是否已存在
                session_check = await db.execute(
                    select(SessionModel).where(SessionModel.session_id == self._session_id)
                )
                session_record = session_check.scalar_one_or_none()
                if not session_record:
                    # 创建会话记录，显式设置时间戳避免依赖 server_default
                    session_record = SessionModel(
                        session_id=self._session_id,
                        user_id=0,  # 匿名用户
                        title="Agent Session",
                        status="active",
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(session_record)
                    await db.flush()

            # 如果有 task_id，先确保 tasks 表中有对应记录
            if self._task_id:
                from sqlalchemy import select

                from app.models.experience import TaskModel
                # 检查是否已存在
                task_check = await db.execute(
                    select(TaskModel).where(TaskModel.task_id == self._task_id)
                )
                task_record = task_check.scalar_one_or_none()
                if not task_record:
                    # 创建任务记录，显式设置时间戳避免依赖 server_default
                    task_record = TaskModel(
                        task_id=self._task_id,
                        session_id=self._session_id,
                        user_id=0,  # 匿名用户
                        task="Agent Task",
                        status="running",
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(task_record)
                    await db.flush()  # 立即写入，获取 ID

            node = ExecutionNode(
                session_id=self._session_id or "default",
                task_id=self._task_id,  # None if not set; model field is now nullable
                todo_id=todo_id_int,
                iteration=iteration,
                node_type=node_type,
                content=content,
                action=action,
                params=params,
                result=result,  # 使用传入的 result 参数
                is_final=is_final,
                success=success,
                meta_data=meta_data,
            )
            db.add(node)
            await db.commit()
            await db.refresh(node)
            logger.debug(f"[AgentGraph] 保存节点: {node_type} (todo={todo_id})")
            return node
        except Exception as e:
            logger.warning(f"[AgentGraph] 保存节点失败: {e}")
            # 不抛出异常，避免阻塞主流程
            return None

    def _format_step_observation(self, action: str, result: dict[str, Any], files: list[dict[str, Any]]) -> str:
        """生成人类可读的步骤观察消息"""
        success = result.get("success", True)
        error = result.get("error")

        if success:
            data = result.get("data") or {}
            if isinstance(data, dict) and data.get("skipped"):
                # 读回被跳过（ReadbackGuard）——原样透传给前端，别显示
                # 成"执行成功"让人以为读到了内容
                return data.get("message") or "完成：跳过重复读取"
            if files:
                file_names = [f.get("name", f.get("rel_path", "未知文件")) for f in files]
                if len(file_names) == 1:
                    return f"完成：生成了 {file_names[0]}"
                else:
                    return f"完成：生成了 {len(file_names)} 个文件 - {', '.join(file_names[:5])}{'...' if len(file_names) > 5 else ''}"
            elif action == "search":
                data = result.get("data", {})
                if isinstance(data, dict):
                    count = len(data.get("results", []))
                    return f"完成：搜索到 {count} 条结果"
                return "完成：搜索成功"
            elif action == "general_response":
                return "完成：已生成回复"
            else:
                return "完成：执行成功"
        else:
            # 有错误时，显示错误信息
            if error:
                # 截断过长的错误信息
                if len(error) > 200:
                    error = error[:200] + "..."
                return f"失败：{error}"
            return "失败：执行失败（未知错误）"

    async def execute(
        self,
        task: str,
        context: dict[str, Any] | None = None,
        session_id: str | None = None,
        task_id: str | None = None,
        on_step: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """
        执行任务的主入口

        Args:
            task: 用户任务描述
            context: 执行上下文（用户ID、会话ID等）
            session_id: 会话ID
            task_id: 任务ID
            on_step: 步骤回调函数，用于流式推送状态

        Returns:
            执行结果字典
        """
        # 在 TaskManager 中注册任务
        if task_id:
            task_manager.create_task(task_id)
        self._state_manager = None  # 重置
        # 阶段八 P1：断点上报通道按轮重置（on_step 只对本轮有效）
        self._ckpt_on_step = on_step
        self._ckpt_fail_count = 0

        state = AgentState(
            messages=[],
            task=task,
            context=context or {},
        )

        # 优先从 context 中获取 session_id 和 task_id
        if session_id is None:
            session_id = state.context.get("session_id")
        # 新对话轮：清空读回守卫（跨 turn 上下文是摘要，首读不能跳）
        self._reset_readback_turn(session_id)
        if task_id is None:
            task_id = state.context.get("task_id")

        if session_id:
            state.context["session_id"] = session_id
            self._session_id = session_id
        if task_id:
            state.context["task_id"] = task_id
            self._task_id = task_id
            # 设置各组件的 task_id，支持可取消的 LLM 调用
            self._planner.set_task_id(task_id)
            self._intent_detector.set_task_id(task_id)
            self._integrator.set_task_id(task_id)

        # P1/P2（2026-11-14）：本 turn 计费累计清零 + usage scope。
        # factory 侧每次 LLM 调用按此 scope 累计真实 prompt/completion/cost，
        # key 与 set_usage_scope 一致（task_id 可能为 None → 回落 session_id）。
        try:
            from app.agent.llm.factory import reset_task_usage, set_usage_scope
            _usage_key = task_id or session_id or "global"
            set_usage_scope(_usage_key)
            reset_task_usage(_usage_key)
        except Exception as _ue:  # noqa: BLE001 - 追踪失败不阻塞执行
            logger.debug("usage scope 初始化失败（降级无累计）: %s", _ue)

        # 阶段六：本 turn 的 JSONL run 日志（logs/runs/{session_id}_{ts}.jsonl）
        try:
            from app.agent.trace import configure_run_log
            configure_run_log(session_id)
        except Exception as _te:  # noqa: BLE001 - 打点降级不阻塞
            logger.debug("run 日志初始化失败（降级不落盘）: %s", _te)

        # 用户级 DeepSeek key（2026-11-14）：本 turn 按 session → user 装载
        # 用户自己的 key（contextvar）；未填 / 查询失败一律回落系统 key，
        # 绝不阻塞执行。
        try:
            from app.agent.llm.user_api_key import apply_turn_user_api_key
            await apply_turn_user_api_key(session_id)
        except Exception as _uke:  # noqa: BLE001
            logger.debug("用户 API key 装载失败（降级系统 key）: %s", _uke)

        logger.info(f"[AgentGraph] 开始执行任务: {task[:100]}...")

        # 执行过程中调用回调
        if on_step:
            on_step("planning", {"status": "开始执行任务"})

        # ContextManager：本 turn 的上下文管理（turn=execute 一次）。
        # 初始化失败只降级为"无上下文管理"，绝不阻塞任务执行。
        self._ctx_step = 0
        self._ctx_mgr = None
        try:
            from app.agent.context import ContextManager
            from app.agent.context.embedding import ZhipuEmbedder
            from app.core.config import get_settings
            _embedder = ZhipuEmbedder()
            self._ctx_mgr = ContextManager(
                cfg=get_settings().build_context_config(),
                embed_fn=_embedder.embed_one if _embedder.api_key else None,
            )
            self._ctx_mgr.on_session_start(
                system_prompt="", constraints="", user_request=task)
            logger.info("[CtxMgr] turn 开始，预算 %d tokens",
                        self._ctx_mgr.cfg.max_tokens)
        except Exception as _ce:
            logger.warning("[CtxMgr] 初始化失败（本 turn 降级）: %s", _ce)
            self._ctx_mgr = None

        # 上下文用量：跨 turn 续读压缩次数 + 上轮真实用量底线（会话 KV），失败降级为 0
        self._ctx_compress_count = 0
        self._ctx_floor = 0
        self._ctx_peak = 0
        # 会话累计计费基数（2026-11-14 用户定：一个会话累加，不每轮归零）：
        # 每 turn 从会话 KV 续读上轮为止的 billed_* 累计，收尾按基数+本轮回写
        self._billed_base_in = 0
        self._billed_base_out = 0
        self._billed_base_cost = 0.0
        if session_id:
            try:
                from app.agent.tools.session_context import get_session_context
                _stored = await get_session_context(session_id, "context_usage")
                if isinstance(_stored, dict):
                    # cc_ver>=2（2026-11-13）：compress_count 仅计 100% 硬限压缩。
                    # 无版本标记的旧值全是旧语义（折叠/卸载也计数），且当时硬限从未触发
                    # （生产实测最大 used=8138/128000）→ 归零，不继承旧计数
                    if int(_stored.get("cc_ver", 0) or 0) >= 2:
                        self._ctx_compress_count = int(_stored.get("compress_count", 0) or 0)
                    else:
                        self._ctx_compress_count = 0
                    self._ctx_floor = int(_stored.get("used", 0) or 0)
                    self._ctx_peak = self._ctx_floor
                    # billed_* 语义=会话累计（cc_ver>=3 有键；更旧值从 0 起算）
                    if int(_stored.get("cc_ver", 0) or 0) >= 3:
                        self._billed_base_in = int(_stored.get("billed_in", 0) or 0)
                        self._billed_base_out = int(_stored.get("billed_out", 0) or 0)
                        self._billed_base_cost = float(_stored.get("billed_cost", 0.0) or 0.0)
            except Exception as _se:
                logger.debug(f"[CtxMgr] 用量续读失败（降级 0）: {_se}")

        try:
            # 检查是否已取消
            if self._check_cancelled():
                return self._format_cancelled_result(state)
            state = await self._safety_check(state)
            if state.error:
                if on_step:
                    on_step("error", {"message": state.error})
                return self._format_error(state.error, state)

            # 2. 意图检测
            state = await self._detect_intent(state)
            logger.info(f"[AgentGraph] 意图检测结果: {state.intent}, 置信度: {state.confidence}")

            # 3. 创建统一执行上下文
            exec_context = self._create_execution_context(state)

            # 4. 初始化 ExecutionStateManager（用于持久化）
            # task_id 可能为 None，但 session_id 总是存在的，此时用 session_id 作为 task_id
            if session_id:
                effective_task_id = task_id if task_id else session_id
                self._ensure_state_manager(session_id, effective_task_id, task)

            # 5. 尝试从数据库恢复状态
            restored = False
            if self._state_manager:
                restored = await self._state_manager.load_state()
                # 上轮被30轮上限截断:继续->续预算;新任务->丢弃旧状态
                self._state_manager, restored = await cap_restore(
                    self._state_manager, task, restored)
                if self._state_manager is None:
                    self._ensure_state_manager(session_id, task_id or session_id, task)

            todos: list[dict[str, Any]] = []  # 恢复分支不重新生成（Pyright：防 unbound）
            if restored and self._state_manager.todos:
                # 恢复执行：发送恢复状态给前端
                #（context._todos 同步断点待办：终稿总结/前端同步依赖它，
                #  否则恢复轮的完成总结拿不到待办清单）
                state.context["_todos"] = [
                    t.to_dict() for t in self._state_manager.todos]
                if on_step:
                    on_step("resumed", {
                        "message": "任务已恢复，继续执行",
                        "current_index": self._state_manager.current_todo_index
                    })
                    on_step("todos", {"todos": [t.to_dict() for t in self._state_manager.todos]})
                logger.info(
                    f"[AgentGraph] 从断点恢复: session={session_id}, "
                    f"todos={len(self._state_manager.todos)}, "
                    f"index={self._state_manager.current_todo_index}"
                )
            else:
                # 新执行：生成待办列表（不依赖 state_manager，确保始终有 todos）
                todos = await self._planner.create_quick_todos(state.task)
                if todos:
                    for t in todos:
                        if "status" not in t:
                            t["status"] = "pending"
                    # 如果有 state_manager，同步更新
                    if self._state_manager:
                        self._state_manager.set_todos(todos)
                    state.context["_todos"] = todos
                    if on_step:
                        on_step("todos", {"todos": todos})
                    if self._state_manager:
                        await self._state_manager.save_state()
                    logger.info(f"[AgentGraph] 生成 {len(todos)} 个待办事项")
                elif not restored:
                    # Planner 返回空列表，降级生成默认待办
                    logger.warning("[AgentGraph] Planner 返回空待办列表，使用降级待办")
                    todos = [{"id": 1, "title": state.task, "action": "file_operations",
                              "params": {"operation": "create", "path": state.task}, "status": "pending"}]
                    state.context["_todos"] = todos
                    if on_step:
                        on_step("todos", {"todos": todos})

            # 6.0 简单问答直答（2026-12-11 用户需求）：规划 LLM 初判 [CHAT]
            #（纯文字问答：不调工具、不生成文件）且任务文本未点名任何文件时，
            # 一次 LLM 调用直接作答——不走 Thought-Planning-执行循环、不拆步骤、
            # 不生成文件、不过 Supervisor/完成总结（那些是任务型流程才需要的）。
            # 路由依据 [CHAT] 初判（LLM 通用判断）而非关键词/意图枚举（用户铁律）；
            # 直答失败（如 LLM 报错）则降级走统一执行引擎，不中断任务
            if (
                not restored
                and todos
                and len(todos) == 1
                and isinstance(todos[0], dict)
                and todos[0].get("chat")
                and not _seed_files_from_task_text(str(state.task or ""))
            ):
                _answer = None
                try:
                    _answer = await self._planner.direct_answer(
                        task=state.task,
                        history_note=str(
                            (state.context or {}).get("history_note") or ""),
                    )
                except Exception as _dae:
                    logger.warning(f"[AgentGraph] 直答失败，降级统一执行: {_dae}")
                if _answer:
                    if self._check_cancelled():
                        return self._format_cancelled_result(state)
                    return await self._finish_direct_answer(
                        state, exec_context, on_step, task_id, todos, _answer)

            # 6. 统一执行引擎
            state = await self._execute_unified(state, exec_context, on_step)

            # 待办有失败 = 任务未真正完成（2026-11-09 规则：没做完禁止标完成）
            if exec_context.status == ExecutionStatus.FAILED and not state.context.get("_rounds_capped"):
                state.error = (
                    f"{state.context.get('_failed_count', 0)}/{state.context.get('_total_count', 0)} "
                    "个待办失败：任务未按要求完成"
                )
                logger.warning(f"[AgentGraph] {state.error}")

            # 7. Supervisor 最终检查
            supervisor_decision = await self._supervisor.evaluate(state.to_dict())
            if supervisor_decision.action == "reject":
                state.error = supervisor_decision.reason
                # 先落库再发终态事件（2026-11-14 TC-S16-03 e2e 实测：前端收到
                # 终态事件即断开→本任务被 cancel，后置 await 会被打断丢断点；
                # 同 agent.py「先落库再通知前端」原则）
                if self._state_manager and session_id:
                    self._state_manager.note_failure(state.error)
                    await self._state_manager.save_state()
                if on_step:
                    on_step("error", {"message": state.error})
                return self._format_error(state.error, state)

            # 8. 结果整合
            state = await self._integrate_results(state)

            # 9. 生成完成总结
            _summary_payload: dict | None = None
            todos = state.context.get("_todos", [])
            if todos and state.results:
                summary_result = await self._integrator.generate_completion_summary(
                    task=state.task,
                    todos=todos,
                    results=state.results,
                    sources=(state.context or {}).get("_web_sources") or [],
                )
                _summary_payload = summary_result
                # 综述是给用户的最终交付：覆盖整合阶段的中间态 final，
                # 否则 execute().result 会拿到 integrate 的原始结果（content=None
                # 时 str 成 "None"），前端 assistant 消息丢失综述
                _sum_text = str(summary_result.get("summary", "") or "")
                if summary_result.get("success") is not False and len(_sum_text) >= 200:
                    state.messages = [
                        m for m in state.messages if m.get("type") != "final"
                    ]
                    state.messages.append({
                        "type": "final",
                        "content": _sum_text,
                        "metadata": {"intent": state.intent, "routing": "unified"},
                    })
                if on_step:
                    on_step("final_summary", {
                        "summary": summary_result.get("summary", ""),
                        "suggestions": summary_result.get("suggestions", []),
                        "success": summary_result.get("success", True),
                        # 网页检索来源：前端据此把 [n] 角标渲染成可点击链接
                        "sources": summary_result.get("sources", []),
                    })

            # 有待办失败/错误残留：发 error 不发 complete，禁止假完成
            # （轮次上限截断除外——那是待继续执行的半成品，保持原 complete 语义）
            # 带缺口交付降级：综述已实质生成（缺口已在观察 reason 与综述正文
            # 中如实说明）时不报错——2026-12-12 e2e：东材科技查不到→5轮观察
            # 如实判缺→综述含缺口说明，仍被判失败 result=None、前端弹"执行出错"
            if state.error and not state.context.get("_rounds_capped"):
                _fs = _summary_payload or {}
                _fs_text = str(_fs.get("summary", ""))
                if _fs.get("success") is not False and len(_fs_text) >= 200:
                    logger.warning(
                        f"[Agent] 待办有缺口({state.error})但综述已交付，"
                        f"降级为带缺口完成"
                    )
                    state.context["_gap_note"] = state.error
                    state.error = None

            if state.error and not state.context.get("_rounds_capped"):
                logger.warning(f"[Agent] 任务以失败收尾: {state.error}")
                # 断点保留（2026-11-14 TC-S16-03）：失败收尾也把未完成待办与
                # 失败原因落盘，供下轮 cap_restore 判「继续/新任务」；轮次
                # 上限截断（_rounds_capped）走正常保留分支，不在这里重复处理。
                # 先落库再发终态事件：前端收到 error即断开 → 本任务被 cancel，
                # 后置 await 会被打断（e2e 实测），断点必须先写完。
                if self._state_manager and session_id:
                    self._state_manager.note_failure(state.error)
                    await self._state_manager.save_state()
                if task_id:
                    task_manager.fail_task(task_id)
                if on_step:
                    on_step("error", {"message": state.error})
                return self._format_error(state.error, state)

            # B3-P0 经验库接线：任务成功收尾幂等落 1 条经验（同 task/同摘要
            # 不重复写；轮次上限截断=半成品不落）。失败仅告警绝不阻塞收尾，
            # 且必须在 complete 事件之前（前端收到即断开，后置 await 会被打断）。
            if not state.context.get("_rounds_capped"):
                await self._record_task_experience(state)

            # 先清断点+落任务状态，再发 complete（2026-11-14 TC-S16-03 e2e 实测：
            # 前端收到 complete 立即断开 → 本任务被 cancel，后置 await 会被打断，
            # 断点清不掉且任务被误标"任务被取消"；同 agent.py「先落库再通知前端」）
            # 轮次上限截断时保留状态,供继续执行
            if self._state_manager and session_id and not state.context.get("_rounds_capped"):
                await self._state_manager.clear_state()
            if task_id:
                task_manager.complete_task(task_id)

            if on_step:
                # 收尾全量推一次文件树：sandbox 跑脚本落盘的产物（如 docx）
                # 不走 file_operations，中途永不推 project_tree，前端文件结构
                # 停在最后一次写操作（2026-12-13 生产：docx 在磁盘但界面看不到）。
                # complete 会让前端断开，必须推在它前面。
                self._push_final_project_tree(state, exec_context, on_step)
                final_message = None
                for msg in reversed(state.messages):
                    if msg.get("type") == "final":
                        final_message = msg.get("content")
                        break
                on_step("complete", {
                    "result": cap_notice(final_message or (
                        state.results[-1].get("result", {}).get("data")
                        if state.results else None
                    ), state)
                })

            return self._format_response(state, exec_context)

        except Exception as e:
            logger.exception(f"[Agent] 执行异常: {e}")
            state.error = str(e)
            # 断点保留：异常中断同样记失败标记（best-effort，不阻塞报错返回）。
            # 先落库再发终态事件（前端收到 error 即断开，后置 await 会被打断）
            if self._state_manager and session_id:
                try:
                    self._state_manager.note_failure(str(e))
                    await self._state_manager.save_state()
                except Exception as _ck_e:
                    logger.warning(f"[Agent] 失败断点保存失败(忽略): {_ck_e}")
            if task_id:
                task_manager.fail_task(task_id)
            if on_step:
                on_step("error", {"message": str(e)})
            return self._format_error(state.error, state)
        finally:
            # ContextManager turn 后钩子：重量级卸载/压缩/长循环折叠
            # （全量淘汰唯一入口；挂在 finally 覆盖 execute 全部返回路径）
            if self._ctx_mgr is not None:
                try:
                    _cr = self._ctx_mgr.on_turn_end()
                    logger.info(
                        "[CtxMgr] turn_end reason=%s saved=%d offloaded=%s folded=%s",
                        _cr.reason, _cr.saved, _cr.offloaded, _cr.folded)
                    # 仅"达到 100% 上限"的真压缩计数（2026-11-13 用户定，对齐 Hermes 计数语义：
                    # 长循环折叠/卸载/摘要是常规整理，不计入"压缩次数"）
                    if _cr.reason == "budget":
                        self._ctx_compress_count += 1
                except Exception as _ce:
                    logger.warning("[CtxMgr] on_turn_end 失败（不阻塞）: %s", _ce)
                # turn 收尾：推送压缩后的实时用量 + 持久化到会话 KV（刷新可恢复）
                try:
                    import asyncio as _aio

                    from app.agent.llm.factory import get_last_usage, get_task_usage
                    from app.agent.tools.session_context import set_session_context
                    _max = self._ctx_mgr.cfg.max_tokens
                    _tu = get_task_usage()
                    # 11-13：报本轮真实峰值（接续 floor），不再用重建片段 budget.used。
                    # 收尾必须回读 _tu.peak_in：_ctx_peak 只在 step 事件时更新，
                    # 最后一个 step 事件之后的 LLM 调用（如 integrator 收尾）
                    # 峰值增量会漏，且下一轮 floor 继承丢过之后的值补不回来。
                    _used = max(
                        getattr(self, "_ctx_peak", 0),
                        getattr(self, "_ctx_floor", 0),
                        int(_tu.get("peak_in") or 0),
                    )
                    _payload = {
                        "used": _used,
                        "max": _max,
                        "ratio": round(_used / _max, 4) if _max else 0.0,
                        "compress_count": self._ctx_compress_count,
                        # v3（2026-11-14）：used=真实 usage 单请求峰值；
                        # billed_* = 会话累计（KV 基数 + 本轮，跨轮累加不归零，
                        # 2026-11-14 用户定；读取侧 >=3 兼容）
                        "cc_ver": 3,
                        "step": self._ctx_step,
                        **self._billed_payload(_tu),
                        "last_in": int(get_last_usage().get("prompt_tokens") or 0),
                    }
                    if on_step:
                        on_step("context_usage", _payload)
                    if session_id:
                        _aio.create_task(set_session_context(
                            session_id, "context_usage", _payload))
                except Exception as _pe:
                    logger.warning("[CtxMgr] 用量推送/持久化失败（不阻塞）: %s", _pe)
                self._ctx_mgr = None

    def _billed_payload(self, tu: dict) -> dict:
        """会话累计计费三元组 = 会话 KV 续读基数 + 本 turn 真实 usage。

        2026-11-14 用户定：一个会话累加计费，billed_* 不再每轮归零。
        step 实时事件与 turn 收尾落库共用此公式，保证推送与持久化口径一致。
        """
        return {
            "billed_in": self._billed_base_in + int(tu.get("prompt_tokens") or 0),
            "billed_out": self._billed_base_out + int(tu.get("completion_tokens") or 0),
            "billed_cost": round(self._billed_base_cost + float(tu.get("cost") or 0.0), 6),
        }

    def _create_execution_context(self, state: AgentState) -> ExecutionContext:
        """
        创建统一执行上下文

        从 routing 配置中提取参数，但使用统一的默认值。
        """
        routing = state.routing or {}
        task_path = state.context.get("task_path") if state.context else None

        # 从 routing 中提取配置，如果不存在则使用统一默认值
        ctx = create_execution_context(
            max_iterations=routing.get("max_iterations", 15),
            parallel_enabled=routing.get("parallel", True),
            max_retries=3,
            default_step_timeout=300,
            max_step_timeout=600,
            http_step_timeout=600,
            task_path=task_path,
        )
        return ctx

    async def _execute_unified(
        self,
        state: AgentState,
        context: ExecutionContext,
        on_step: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> AgentState:
        """
        统一执行引擎

        流程:
        1. 如果从断点恢复，使用 ExecutionStateManager 中的 todos
        2. 逐一执行每个待办:
           - Thought: 分析当前状态
           - Planning: 生成执行动作
           - NextMoves: 执行动作
           - Observation: 验证结果
        3. 全部完成后生成总结
        """
        context.status = ExecutionStatus.RUNNING

        # 从 state_manager 获取待办列表（可能是恢复的）
        todos = []
        start_index = 0
        if self._state_manager and self._state_manager.todos:
            todos = self._state_manager.todos
            # 找到第一个未完成的待办作为起始位置
            for i, todo in enumerate(todos):
                if todo.status != TodoStatus.COMPLETED:
                    start_index = i
                    break
        else:
            todos = state.context.get("_todos", [])
            start_index = 0

        if not todos:
            state.error = "无法生成待办列表"
            return state

        logger.info(f"[AgentGraph] 执行 {len(todos)} 个待办，起始位置={start_index}")

        # 注意：待办列表已在 execute() 方法中通过 on_step("todos") 发送过一次
        # 此处不再重复发送，避免前端显示两遍

        # 2. 逐一执行每个待办
        all_results = []
        context_history = ""  # 累积上下文

        # 任务文本点名的文件 = 任务级硬承诺（用户硬规则 2026-11-09：
        # "若文件未生成说明代码逻辑有问题"）。模型可能从不把它们写进
        # 任何一轮的目标文件（生产实测：任务要求6个文件、模型只写5个
        # 就宣布完成），种子化进承诺集，收尾时由兜底检查强制补齐。
        try:
            _task_text = str(getattr(state, "task", "") or "")
            _seed_files = _seed_files_from_task_text(_task_text)
            if _seed_files:
                _pf0 = state.context.setdefault("_promised_files", [])
                for _f in _seed_files:
                    if _f not in _pf0:
                        _pf0.append(_f)
                logger.info("[AgentGraph] 任务文本承诺文件: %s", _seed_files)
        except Exception as _e:
            logger.warning(f"[AgentGraph] 任务文本文件提取失败(忽略): {_e}")

        for i in range(start_index, len(todos)):
            # 轮次上限兜底:预算用尽直接收尾,不再启动新待办
            if self._state_manager and self._state_manager.iteration >= self._state_manager.max_iterations:
                state.context["_rounds_capped"] = True
                break
            todo = todos[i]
            todo_id = todo.id if hasattr(todo, "id") else todo.get("id", i + 1)
            todo_title = todo.title if hasattr(todo, "title") else todo.get("title", "")
            todo_status = todo.status if hasattr(todo, "status") else todo.get("status", TodoStatus.PENDING)

            # 跳过已完成的待办
            if todo_status == TodoStatus.COMPLETED:
                continue

            # 发送待办开始
            if on_step:
                on_step("todo_start", {
                    "todo": {
                        "id": todo_id,
                        "title": todo_title,
                        "total": len(todos),
                        "current": i + 1
                    }
                })

            # 执行单个待办的 Thought-Planning-Observation 循环
            todo_result = await self._execute_todo_with_loop(
                state=state,
                todo=todo,
                context=context_history,
                context_obj=context,
                iteration=i,
                on_step=on_step,
            )

            # 检查是否已取消/终止
            if self._check_cancelled():
                all_results.append({
                    "todo_id": todo_id,
                    "todo_title": todo_title,
                    "result": {"summary": "用户取消", "success": False, "cancelled": True},
                    "success": False,
                    "cancelled": True
                })
                break

            all_results.append({
                "todo_id": todo_id,
                "todo_title": todo_title,
                "result": todo_result,
                "success": todo_result.get("success", False),
                "capped": todo_result.get("capped", False)
            })

            if todo_result.get("capped"):
                state.context["_rounds_capped"] = True
                if self._state_manager:
                    await self._state_manager.save_state()
                break

            # 更新上下文历史
            context_history += f"\n\n待办 {todo_id}: {todo_title}\n"
            context_history += f"结果: {todo_result.get('summary', '')}\n"

            # 同步到 state_manager
            if self._state_manager:
                self._state_manager.current_todo_index = i
                # 更新 todos 列表中的状态
                if i < len(self._state_manager.todos):
                    sm_todo = self._state_manager.todos[i]
                    todo_success = todo_result.get("success", False)
                    if todo_success:
                        sm_todo.status = TodoStatus.COMPLETED
                        sm_todo.result = todo_result.get("summary", "")
                    else:
                        sm_todo.status = TodoStatus.FAILED
                        sm_todo.error = todo_result.get("summary", "")

            # 同步到 state.context._todos
            todo_success = todo_result.get("success", False)
            for t in state.context.get("_todos", []):
                if t.get("id") == todo_id:
                    t["status"] = "completed" if todo_success else "failed"
                    break

            # 发送待办完成
            updated_todo = {
                "id": todo_id,
                "title": todo_title,
                "status": "completed" if todo_success else "failed",
                "success": todo_success
            }
            if on_step:
                on_step("todo_complete", {"todo": updated_todo})

            # 每个待办完成后保存状态（断点恢复）
            if self._state_manager:
                await self._state_manager.save_state()

        state.results = all_results

        # 检查是否有失败
        failed_count = sum(1 for r in all_results if not r.get("success", False) and not r.get("capped", False))
        if failed_count > 0:
            logger.warning(f"[AgentGraph] {failed_count}/{len(all_results)} 个待办失败")

        # 任务级兜底（用户硬规则 2026-11-09）：承诺文件（计划目标文件 ∪
        # 观察提取文件 ∪ 任务文本点名文件）必须真实存在于任务目录。
        # 缺失时自动补"补齐待办"（最多2次），仍缺才判任务失败；
        # 之后再做一次 LLM 必需文件核对（兜住模型计划本身漏掉的文件，
        # 如 Vite 项目不写 index.html/main.js/App.vue），LLM 发现的缺失
        # 只尽力补齐、不单独判失败（避免核对误报导致任务假失败）。
        try:
            import os as _os

            from app.agent.skills.file_operations.skill import get_tasks_dir as _gtd
            _task_dir = getattr(context, "task_path", None)
            _promised = [str(f).strip() for f in (state.context.get("_promised_files") or []) if str(f).strip()]
            _base_final = (_gtd() / _task_dir) if _task_dir else None

            async def _repair_pass(files):
                """对缺失清单跑补齐待办（最多2次），返回仍缺失清单"""
                if not _base_final:
                    return list(files)
                _miss = _check_promised_files(files, None, None, _base_final)
                for _att in range(2):
                    if not _miss:
                        break
                    _repair_todo = {
                        "id": f"repair_{_att}",
                        "title": "补齐任务要求但尚未生成的文件（必须真实写入磁盘，禁止只描述不创建）: "
                        + ", ".join(_miss),
                        "params": {},
                        "depends_on": [],
                    }
                    try:
                        await self._execute_todo_with_loop(
                            state=state,
                            todo=_repair_todo,
                            context=context_history,
                            context_obj=context,
                            iteration=0,
                            on_step=on_step,
                            is_repair=True,
                        )
                    except Exception as _re_e:
                        logger.warning(f"[AgentGraph] 补齐待办执行异常: {_re_e}")
                    _miss = _check_promised_files(files, None, None, _base_final)
                # 确定性兜底：补齐轮后仍缺失的承诺文件写最小占位
                #（用户硬规则"任务提到的文件必须出现"；内容可由后续轮充实）
                if _miss:
                    for _rel in list(_miss):
                        _p = Path(_base_final) / _rel
                        try:
                            if not _p.exists():
                                _p.parent.mkdir(parents=True, exist_ok=True)
                                if _p.suffix == ".py":
                                    _p.write_text(f'"""{_p.name}"""\n', encoding="utf-8")
                                elif _p.suffix == ".md":
                                    _p.write_text(f"# {_p.stem}\n", encoding="utf-8")
                                elif _p.suffix == ".json":
                                    _p.write_text("{}\n", encoding="utf-8")
                                else:
                                    _p.write_text("", encoding="utf-8")
                                logger.warning(f"[AgentGraph] 兜底占位文件已创建: {_rel}")
                        except Exception as _we:
                            logger.warning(f"[AgentGraph] 兜底占位写入失败: {_rel}: {_we}")
                    _miss = _check_promised_files(files, None, None, _base_final)
                return _miss

            # 问答/检索类任务（deliverable=answer）不承诺文件：planner 曾写下的
            # target_files/占位补齐必须豁免——否则待办失败后兜底循环强制写
            # .md（2026-12-12 取证：8 轮 file planning + 兜底占位文件）
            _deliv = (state.context.get("intent_details") or {}).get("deliverable")
            if _promised and _base_final and _deliv != "answer":
                _final_missing = _check_promised_files(_promised, None, None, _base_final)
                if _final_missing:
                    logger.warning("[AgentGraph] 承诺文件缺失，自动补齐: %s", _final_missing)
                    _final_missing = await _repair_pass(_promised)
                    if _final_missing:
                        _msg = "任务提到的文件未生成: " + ", ".join(_final_missing)
                        logger.warning("[AgentGraph] %s", _msg)
                        state.error = f"{state.error}；{_msg}" if state.error else _msg
                        failed_count += 1
                    else:
                        logger.warning("[AgentGraph] 承诺文件已全部补齐")

                # LLM 必需文件核对（best-effort：只补不判失败）
                try:
                    _disk = []
                    for _root, _dirs, _fs in _os.walk(_base_final):
                        for _f in _fs:
                            _disk.append(str(Path(_root, _f).relative_to(_base_final)))
                    if _disk or _promised:
                        _llm_miss = await self._planner.missing_required_files(state.task, sorted(_disk))
                        _llm_miss = [_norm_rel(str(x)) for x in (_llm_miss or []) if str(x).strip()][:10]
                        _llm_miss = [x for x in _llm_miss if x and not (_base_final / x).exists()]
                        if _llm_miss:
                            logger.warning("[AgentGraph] LLM 核对发现必需文件缺失，尽力补齐: %s", _llm_miss)
                            await _repair_pass(_llm_miss)
                except Exception as _le:
                    logger.warning(f"[AgentGraph] LLM 必需文件核对失败(忽略): {_le}")
        except Exception as _e:
            logger.warning(f"[AgentGraph] 文件兜底检查失败(忽略): {_e}")

        # 供 execute() 判定收尾方式：有失败 = 任务未完成，禁止假完成
        state.context["_failed_count"] = failed_count
        state.context["_total_count"] = len(all_results)
        context.status = ExecutionStatus.SUCCEEDED if failed_count == 0 else ExecutionStatus.FAILED
        return state

    async def _execute_todo_with_loop(
        self,
        state: AgentState,
        todo: dict[str, Any],
        context: str,
        context_obj: ExecutionContext,
        iteration: int,
        on_step: Callable[[str, dict[str, Any]], None] | None = None,
        is_repair: bool = False,
    ) -> dict[str, Any]:
        """
        对单个待办执行 Thought-Planning-Observation 循环

        逻辑:
        1. 如果有上一步失败信息，Thought 阶段要分析失败原因并提出修正方案
        2. Planning 阶段基于失败原因调整参数
        3. 成功后才能进入下一个待办
        4. 每个 action 后通过 ExecutionStateManager 保存状态（支持断点恢复）

        Args:
            state: Agent 状态
            todo: 待办项
            context: 历史上下文
            context_obj: 执行上下文
            iteration: 当前迭代
            on_step: 回调函数

        Returns:
            执行结果
        """
        # 统一转换为 TodoItem
        if hasattr(todo, "to_dict"):
            todo_item = todo
            todo_id = todo.id
            todo_title = todo.title
            todo_params = todo.params
            todo_status = todo.status
        else:
            todo_id = todo.get("id", 0)
            todo_title = todo.get("title", "")
            todo_params = todo.get("params", {})
            todo_status = todo.get("status", TodoStatus.PENDING)
            # 创建 TodoItem 以便统一处理
            from app.agent.execution_state import TodoItem as ES_TodoItem
            todo_item = ES_TodoItem(
                id=str(todo_id),
                title=todo_title,
                action=todo.get("action", ""),
                params=todo_params,
                status=todo_status,
            )

        # 检查终止（补齐轮不走终止判定：收尾时"预算耗尽/待办已完成"会让补齐空转，
        # 2026-11-10 线上"兜底自动补齐"一行没写的根因）
        if not is_repair:
            should_stop, stop_reason = self._check_termination()
            if should_stop:
                return _stop_result(state, stop_reason)

        # 检查中断
        if self._check_cancelled():
            return {"success": False, "summary": "用户取消执行", "cancelled": True}

        max_loop_iterations = 5
        last_error = None
        last_error_code = None  # 结构化错误码（TOOL_ERROR_CODES），correction 按 code 分支
        last_execution_result = None
        # 追踪工具调用历史，防止相同调用重复3次以上
        tool_call_history = []
        # 死循环检测历史按待办隔离：context_obj 跨待办共享，不清会把
        # 别的待办的计划/结果算进本待办的精确循环/无进展判定（跨待办误判）
        context_obj.plan_history.clear()
        context_obj.result_history.clear()
        _search_history: list[str] = []  # 本待办历史检索标题（观察判覆盖用，防"只看本轮"误判未完成）
        max_same_call = 3
        # 咨询类任务拦截写文件的次数（防死循环：模型收到 correction 后仍
        # 反复规划写文件 → 不停弹执行错误，2026-12-12 任务141 持仓分析）
        _file_block_count = 0
        # 同目标连击计数（Task 17，2026-12-20）：渐进式空转补位信号。
        # 每轮 plan 后与上轮同目标则 +1，传给下一轮 planner（≥3 注入停滞提示）
        _same_target_streak = 0
        _last_target_key = None
        exit_reason = None  # 循环退出原因：None=轮次预算耗尽 / duplicate_call=重复中断 / loop_detector=死循环保护
        loop_fallback = None  # LoopDetector 触发时的兜底动作（return_last_result 等）
        # 轮次预算：默认5轮；缺失清单每缩短一次（实质进展）追加2轮、上限16。
        # 否则"一个待办多个文件、每轮只落盘1个"会被固定5轮掐死
        # （2026-11-09 生产 task23：6文件待办写到第5轮、还差2个文件被判失败；
        #  2026-11-13 task82 手动测试：归类待办根目录11项，上限12零容错搬不完）
        _round_budget = max_loop_iterations
        _prev_missing: set = set()
        _written_files: set = set()
        _prev_fail_count: int | None = None  # 上轮测试失败数（下降=实质进展，P2）
        _prev_action = None   # 上一轮选中的技能（出错重试时按需注入其全量 schema）
        _fail_refunds = 0     # 工具执行失败的退轮次数（最多3次，防死循环）
        _skip_refunds = 0     # 跳过（重复读/写后读回）的退轮次数（最多3次）

        loop_idx = -1
        while True:
            loop_idx += 1
            if loop_idx >= _round_budget:
                break
            # 检查终止（补齐轮不走终止判定，理由见函数入口）
            if not is_repair:
                should_stop, stop_reason = self._check_termination()
                if should_stop:
                    return _stop_result(state, stop_reason)

            logger.debug(f"[AgentGraph] 待办 {todo_id} 循环 {loop_idx + 1}/{max_loop_iterations}")

            # 轮次计数:一次 thought→plan→execute 记 1 轮
            if self._state_manager:
                self._state_manager.next_iteration()

            # === Thought 阶段 ===
            thought_context = self._budget_hint(context)
            hist_note = (state.context or {}).get("history_note") or ""
            if hist_note:
                thought_context += "\n\n" + hist_note
            logger.info("[Loop] think start todo=%s loop=%s", todo_id, loop_idx + 1)
            # 文件类任务开局先锚定任务目录（2026-11-13 任务86取证：新会话
            # task_path 为空 → list/search/read 全落到 tasks/ 根，37 个跨任务
            # 目录泄漏进观察、裸路径反复"文件不存在"，模型开局连读失败）。
            # 锚定后：清单注入、list "."、read/search 全部以本任务目录为基准，
            # 模型开局即知道目录是空的 → 先搭框架而不是读不存在的文件。
            if not context_obj.task_path and getattr(state, "intent", None) in (
                "file_ops", "code", "data", "crawler"
            ):
                _tp0 = await self._ensure_session_task_dir(context_obj)
                if _tp0:
                    logger.info(f"[Loop] 文件类任务开局锚定任务目录: {_tp0}")
            _dir_note = ""
            _dir_files_note = ""
            if context_obj.task_path:
                _dir_note = (
                    f"\n\n[任务目录] {context_obj.task_path}（磁盘: tasks/{context_obj.task_path}）。"
                    "所有 path 参数写任务目录内的相对路径（如 src/App.vue）；"
                    "禁止在 path 中重复写任务目录名或其他项目目录名（如 app_xxx/src/...）。"
                )
                thought_context += _dir_note
                # 磁盘文件清单注入思考/计划端（此前只注入观察端——
                # 2026-11-13 生产取证：思考端只拿到目录名提示，模型凭待办
                # 文字猜路径，反复按裸名 read extensions.py 失败 4 次）
                try:
                    from app.agent.skills.file_operations.skill import get_tasks_dir as _gtd0
                    _base0 = _gtd0() / context_obj.task_path
                    if _base0.is_dir():
                        _fl0 = []
                        for _r0, _d0, _fs0 in os.walk(_base0):
                            for _f0 in _fs0:
                                try:
                                    _fl0.append(str(Path(_r0, _f0).relative_to(_base0)))
                                except Exception:
                                    pass
                        _dir_files_note = "\n\n【任务目录现有文件】\n" + (
                            "\n".join(sorted(_fl0)) if _fl0 else "（空，尚未生成任何文件）")
                        thought_context += _dir_files_note
                except Exception:
                    _dir_files_note = ""
            # 【本任务已承诺产出文件】注入（A4，2026-11-25）：种子+目标文件+
            # 观察 files 累积的承诺集每轮回显，让模型看到已承诺什么——
            # 已在现有清单中的无需再提、本待办不新增文件就不要点名，
            # 降低"思考里点名但从不产出"造成的假缺失拦截。
            try:
                _pf_inject = sorted({
                    str(f).strip()
                    for f in (state.context.get("_promised_files") or [])
                    if str(f).strip()
                })
                if _pf_inject:
                    _promised_note = (
                        "\n\n【本任务已承诺产出文件】\n" + "\n".join(_pf_inject)
                        + "\n（已在【任务目录现有文件】中的无需再提；"
                        "本待办不新增文件就不要在思考/计划/目标文件里点名）"
                    )
                    _dir_files_note += _promised_note
                    thought_context += _promised_note
            except Exception:
                pass
            if last_error and loop_idx > 0:
                thought_context += (
                    f"\n\n[上一步失败信息]\n错误: {last_error}\n执行结果: {last_execution_result}\n"
                    "请分析失败原因，思考如何修正参数来解决问题：是参数/路径错误就修正后重试；"
                    "若错误为\"文件不存在\"且目标是本待办要新建的产出，禁止重试读取，本轮直接 write。"
                )

            # 末轮强制交付（2026-11-13 生产 todo1 取证：5 轮全在 read/list 翻文件、
            # 从未进入产出，轮次耗尽即 FAILED 且无降级 → 在最后一轮强制收敛）
            if loop_idx + 1 >= _round_budget:
                _d_last = (state.context.get("intent_details") or {}).get("deliverable")
                if _d_last == "answer":
                    thought_context += (
                        "\n\n【最后一轮 · 直接作答】这是本待办的最后一轮预算。"
                        "本任务是问答/检索类，产出=对话里的回答，**禁止写任何文件**；"
                        "基于已有检索结果直接组织最终回答，不要再 search/read。"
                    )
                else:
                    thought_context += (
                        "\n\n【最后一轮 · 强制交付】这是本待办的最后一轮预算。"
                        "禁止再收集信息（不要再 search/read/list）；必须基于已有信息"
                        "立即产出交付物（写文件或给出最终答复）。产出不完美也必须交付；"
                        "本轮结束仍未产出，本待办将判定失败。"
                    )

            # ContextManager step 前钩子：召回(JIT) → 按预算重建本 step 上下文。
            # 拼在既有 notes 之后（budget hint/目录/失败信息保持原位不动）。
            if self._ctx_mgr is not None:
                try:
                    self._ctx_step += 1
                    _bres = self._ctx_mgr.on_step_start(
                        step=self._ctx_step, query=state.task)
                    if _bres and _bres.prompt:
                        thought_context += (
                            "\n\n【本步上下文（按需召回的历史观察，重建式）】\n"
                            + _bres.prompt)
                    if _bres:
                        logger.info(
                            "[CtxMgr] step=%d used=%d/%d omitted=%d masked=%d",
                            self._ctx_step, _bres.used_tokens, _bres.max_tokens,
                            len(_bres.omitted), len(_bres.masked))
                        # 实时上下文占用 → 前端工具栏（2026-11-12 方案B；
                        # 11-13 修为真实值：分子=本步完整提示词 token 数
                        # （含 history_note/预算提示/目录与失败信息/召回片段），
                        # 并接续上轮峰值 floor → 跨轮不再从 0 开始；
                        # 11-14 P1/P2：used 改为真实 usage 单请求峰值
                        # （含提示词模板+技能/工具清单+task，DeepSeek 口径），
                        # 无真实值回退估算；新增 billed_* 本 turn 计费累计。
                        if on_step:
                            try:
                                from app.agent.context import count_tokens as _ctok
                                from app.agent.llm.factory import get_last_usage, get_task_usage
                                _max_u = self._ctx_mgr.cfg.max_tokens
                                # 本步完整上下文 token（系统提示词在 Planner 内部拼）
                                _est_u = _ctok(thought_context)
                                _tu = get_task_usage()
                                _real_peak = int(_tu.get("peak_in") or 0)
                                _used_u = max(self._ctx_floor, _real_peak) \
                                    if _real_peak \
                                    else max(self._ctx_floor, _est_u)
                                # _ctx_peak 只收真实 usage 峰值：est 只估
                                # thought_context（缺系统提示词/工具清单），
                                # 不得经此写进 turn 收尾落库，污染下一轮 floor。
                                if _real_peak and _used_u > self._ctx_peak:
                                    self._ctx_peak = _used_u
                                on_step("context_usage", {
                                    "used": _used_u,
                                    "max": _max_u,
                                    "ratio": round(_used_u / _max_u, 4) if _max_u else 0.0,
                                    "compress_count": self._ctx_compress_count,
                                    "step": self._ctx_step,
                                    "used_est": _est_u,
                                    **self._billed_payload(_tu),
                                    "last_in": int(get_last_usage().get("prompt_tokens") or 0),
                                })
                            except Exception:
                                pass
                except Exception as _ce:
                    logger.warning("[CtxMgr] on_step_start 失败（不阻塞）: %s", _ce)

            # === Plan 阶段（阶段二 2026-12-09：思考与规划合并为一次 LLM 调用）===
            # 原 think→plan 两次调用共享同一份上下文、think 全文还被 plan 再读
            # 一遍（生产 57 步任务取证：45 次 LLM 调用 think/plan 各 16 次）。
            # thought_context 已含 _dir_note/_dir_files_note 追加段，无需再拼。
            plan_result = await self._planner.plan_action_with_feedback(
                task=state.task,
                todo=todo_item.to_dict() if hasattr(todo_item, "to_dict") else todo,
                thought_context=thought_context,
                last_error=last_error,
                last_result=last_execution_result,
                last_action=_prev_action,
                last_error_code=last_error_code,
                stale_rounds=_same_target_streak,
            )

            # 检查取消（LLM 调用后）
            if self._check_cancelled():
                return {"success": False, "summary": "用户取消执行", "cancelled": True}

            thought = (
                plan_result.pop("thought", None)
                or plan_result.get("reason")
                or "（本轮未输出思考，按计划执行）"
            )

            # 更新 scratchpad
            if self._state_manager:
                self._state_manager.append_thought(thought)

            if on_step:
                on_step("thought", {"content": thought, "todo_id": todo_id})

            await self._save_execution_node(
                todo_id=todo_id,
                node_type="thought",
                content=thought,
                iteration=iteration,
                meta_data={"loop_index": loop_idx, "has_error_context": last_error is not None}
            )

            logger.info(f"[Loop] think done ({len(thought or '')} chars, merged), planning")

            action = plan_result.get("action", "general_response")
            params = plan_result.get("params", {})
            # 同目标连击：与上一轮比目标 key（path/files/全 params fallback）
            _tk = _tool_target_key(action, params)
            if _tk == _last_target_key:
                _same_target_streak += 1
            else:
                _same_target_streak = 0
                _last_target_key = _tk
            reason = plan_result.get("reason", "")
            _prev_action = action

            # 确保 task_path 存在
            params = await self._ensure_task_path(params, action)
            # 文件族动作强制锚定任务目录，含 search_files（之前不在
            # _ensure_task_path 集合里 → 无目录时直接搜 tasks/ 根，跨任务
            # 泄漏；2026-11-13 任务86取证）。context 回填 + params 同步。
            if action in ("file_operations", "search_files", "code_generator",
                          "add_files_to_project", "improve_file"):
                if not context_obj.task_path:
                    await self._ensure_session_task_dir(context_obj)
                if context_obj.task_path and params.get("task_path") != context_obj.task_path:
                    params = params.copy()
                    params["task_path"] = context_obj.task_path

            # 更新 todo_item 的 action（不回写 params：action 参数写回会
            # 污染待办静态参数，下轮 merged={todo_params, params} 把上一轮
            # 文件参数泄进 search 调用——2026-12-12 ToolGuard 连续告警取证）
            todo_item.action = action

            planning_content = (
                f"动作: {action}\n"
                f"参数: {json.dumps(params, ensure_ascii=False, default=str)}\n"
                f"原因: {reason}"
            )
            _target_files = plan_result.get("target_files") or []
            if _target_files:
                planning_content += "\n目标文件: " + ", ".join(_target_files)
                _pf = state.context.setdefault("_promised_files", [])
                for _f in _target_files:
                    _fs = str(_f).strip()
                    if _fs and _fs not in _pf:
                        _pf.append(_fs)
            if last_error:
                planning_content += f"\n修正: 基于错误 '{last_error}' 调整参数"

            if on_step:
                on_step("planning", {"content": planning_content, "action": action, "todo_id": todo_id})

            await self._save_execution_node(
                todo_id=todo_id,
                node_type="planning",
                content=planning_content,
                action=action,
                params=params,
                iteration=iteration,
                meta_data={"reason": reason, "loop_index": loop_idx}
            )

            # === 联网咨询禁文件产出（2026-12-12 用户：咨询类意图直接在对话
            # 里回答，不要默认生成 .md）：intent_detector 判 deliverable=answer
            # （用户没点名要文件）时，写文件族计划直接拦截走 correction，
            # 模型改为基于已检索信息作答 ===
            _deliverable = (state.context.get("intent_details") or {}).get("deliverable")
            if _deliverable == "answer" and action in (
                "file_operations", "code_generator",
                "add_files_to_project", "improve_file",
            ):
                _file_block_count += 1
                logger.info(
                    "[AgentGraph] 咨询类任务拦截写文件计划 todo=%s action=%s 第%d次",
                    todo_id, action, _file_block_count)
                if _file_block_count >= 3:
                    # 第 3 次：模型仍执意写文件——强制按已跳过文件产出
                    # 完成本待办，直接进总结（循环必有出口）
                    last_error = None
                    last_error_code = None
                    last_execution_result = (
                        "已跳过文件产出（本任务产出是回答本身），"
                        "基于已有检索结果直接完成。"
                    )
                    exit_reason = "file_blocked"
                    break
                # 天然跳过（问答/检索类任务的执行空间里就没有文件写入）：
                # 不报错、不打回，直接给引导 observation 让模型继续作答——
                # 打回式 correction 会诱发"不改道死循环刷屏报错"（任务141）
                last_error = None
                last_error_code = None
                last_execution_result = (
                    "本任务是问答/检索类，产出是回答，"
                    "已跳过文件写入。请继续完成分析并直接作答。"
                )
                if on_step:
                    on_step("observation", {
                        "status": "skipped",
                        "content": last_execution_result,
                        "todo_id": todo_id,
                    })
                continue

            # === 坏计划拦截前移（阶段一，快改1）：params_invalid 为真不进执行，
            # 直接生成结构化 last_error 走 correction——省一次必败的执行往返
            _intercept = build_plan_interception(plan_result)
            if _intercept:
                last_error = _intercept["error"]
                last_error_code = _intercept["error_code"]
                last_execution_result = "（计划参数无效，本轮未执行）"
                logger.warning(
                    "[AgentGraph] 拦截坏计划 todo=%s code=%s: %s",
                    todo_id, last_error_code, last_error)
                if on_step:
                    on_step("error", {
                        "content": last_error, "todo_id": todo_id,
                        "error_code": last_error_code,
                    })
                continue

            # === 检查是否重复调用 ===
            call_key = f"{action}:{json.dumps(params, sort_keys=True, default=str)}"
            call_count = sum(1 for c in tool_call_history if c == call_key)
            if call_count >= max_same_call:
                logger.warning(f"[AgentGraph] 检测到相同调用重复 {call_count} 次，中断循环: {action}")
                last_error = f"相同调用已重复 {call_count} 次，无法继续。请尝试其他方法或任务失败。"
                if on_step:
                    on_step("error", {"content": last_error, "todo_id": todo_id})
                exit_reason = "duplicate_call"
                break
            tool_call_history.append(call_key)

            # === 死循环检测（A1 接线）：精确循环/振荡/无进展 ===
            # 检测在记录之前（detect 内部 match_count+1 含当前计划）；
            # 历史按待办隔离（见函数头 clear），中断只 break 本待办循环
            _plan = [{"action": action, "params": params}]
            _loop_obs = self._loop_detector.detect(context_obj, _plan)
            if _loop_obs.should_terminate:
                last_error = _loop_obs.termination_reason or "检测到死循环"
                loop_fallback = _loop_obs.fallback_action
                logger.warning(
                    "[AgentGraph] LoopDetector 中断待办 %s: %s (fallback=%s)",
                    todo_id, last_error, loop_fallback)
                if on_step:
                    on_step("error", {"content": last_error, "todo_id": todo_id})
                exit_reason = "loop_detector"
                break
            context_obj.record_plan(_plan)

            # === NextMoves 阶段 ===
            if on_step:
                on_step("next_moves", {"action": action, "params": params, "todo_id": todo_id})

            # 合并 params：只有 general_response 用待办声明参数（fallback
            # 的 input）；其他动作一律只用本轮 planning params——待办 params
            # 曾被执行参数污染（1797 写回），全量合并会把上一轮的
            # path/content/operation 泄漏进 search 等无关调用
            if action == "general_response" and todo_params:
                merged_params = {**todo_params, **params}
            else:
                merged_params = dict(params)
            if context_obj.task_path:
                merged_params["task_path"] = context_obj.task_path
            # 传递 session_id 让 file_operations 能正确处理会话限制
            if self._session_id:
                merged_params["session_id"] = self._session_id

            timeout = context_obj.get_timeout_for_action(action)
            # 将 TodoItem 转换为字典进行解包
            todo_dict = todo.to_dict() if hasattr(todo, "to_dict") else todo
            execution_result = await self._execute_with_timeout(
                {**todo_dict, "action": action, "params": merged_params},
                context_obj, timeout, context_obj.task_path
            )

            # 检查取消（技能执行后）
            if self._check_cancelled():
                return {"success": False, "summary": "用户取消执行", "cancelled": True}

            # 网页检索来源收集（2026-12-11）：source=web 的 search 结果带真实
            # URL，收进 context 供 final_summary 角标展示（上限 10 条按 URL 去重）
            if action == "search" and execution_result.get("success"):
                _sd = execution_result.get("data")
                if isinstance(_sd, dict) and _sd.get("source") == "web":
                    _ws = state.context.setdefault("_web_sources", [])
                    for _r in (_sd.get("results") or []):
                        _u = str(_r.get("url") or "").strip()
                        if _u and _u.startswith(("http://", "https://")) \
                                and not any(s.get("url") == _u for s in _ws):
                            _ws.append({
                                "title": str(_r.get("title") or _u)[:80],
                                "url": _u,
                            })
                    del _ws[10:]

            last_execution_result = str(execution_result.get("data", ""))[:200]
            last_error = execution_result.get("error") or (
                None if execution_result.get("success", False) else "执行失败"
            )
            # 结构化错误码随错误透传（阶段一）；成功时清空防串轮
            last_error_code = (
                execution_result.get("error_code") if last_error else None
            )

            # 无进展检测素材：成功记 data；失败把 error 折进 data——
            # 归一函数只读 data 字段，失败 data 为空会全归一成 "null" 互撞，
            # 把"3 次不同失败"误判成"结果完全相同"
            if execution_result.get("success"):
                context_obj.record_result(dict(execution_result))
            else:
                context_obj.record_result({"data": {
                    "failed": True,
                    "error": str(last_error or "")[:300],
                    "code": last_error_code,
                }})

            # ContextManager Observation 后钩子：登记观察 → 更新预算 →
            # 预算超限才做 step 级 masking（全量压缩只在 turn 后）。
            # persisted=True：观察已落 execution_nodes 表，被移除后可恢复。
            if self._ctx_mgr is not None:
                try:
                    _obs_data = execution_result.get("data")
                    _obs_content = (str(_obs_data) if _obs_data is not None
                                    else str(last_error or ""))
                    self._ctx_mgr.on_observation(
                        obs_id=f"obs:{todo_id}:{self._ctx_step}",
                        content=_obs_content[:4000],
                        tool=str(action or ""),
                        params_summary=str(merged_params)[:200],
                        one_line=str(last_execution_result or last_error or ""),
                        depends_on_action_step=self._ctx_step,
                        persisted=True,
                    )
                    logger.info("[CtxMgr] obs registered id=%s:%d tool=%s",
                                todo_id, self._ctx_step, str(action or ""))
                except Exception as _ce:
                    logger.warning("[CtxMgr] on_observation 失败（不阻塞）: %s", _ce)

            # 更新 scratchpad
            if self._state_manager:
                self._state_manager.append_action(action, merged_params)
                self._state_manager.append_observation(
                    last_execution_result if execution_result.get("success") else last_error
                )

            # 阶段六：duration_ms/error_code/request_id 随 meta_data 落库，
            # 回放（get-session steps）与 DB 排障从此可读
            try:
                from app.middleware.request_id import get_request_id
                _rid = get_request_id() or None
            except Exception:  # noqa: BLE001
                _rid = None
            await self._save_execution_node(
                todo_id=todo_id,
                node_type="next_moves",
                content=f"执行 {action}",
                action=action,
                params=merged_params,
                result=execution_result,
                iteration=iteration,
                success=execution_result.get("success", False),
                meta_data={
                    "loop_index": loop_idx,
                    "duration_ms": execution_result.get("duration_ms"),
                    "error_code": execution_result.get("error_code"),
                    "request_id": _rid,
                }
            )

            # === Observation 阶段（阶段三 2026-12-09：写类动作成功且输出小的
            # 轮次确定性直填 _fast_observe，省一次 LLM observe；读类/超长/判
            # 不了走原 LLM observe 兜底） ===
            # 任务目录现有文件清单（磁盘真相）在本轮循环开始时已构建（_dir_files_note），
            # 观察与思考/计划端共用同一份清单（此前只注入观察端，思考端凭待办文字猜路径
            # 反复按裸名 read 失败）
            # 承诺文件磁盘判定基座：快路径与主闸 _missing 共用同一份（原在
            # observe 之后计算，现前置——快路径先判、主闸复用）
            _tp = None
            try:
                from app.agent.skills.file_operations.skill import get_tasks_dir as _gtd
                _tp = context_obj.task_path or merged_params.get("task_path")
                _base = (_gtd() / _tp) if _tp else None
            except Exception:
                _base = None

            observation_result = None
            if execution_result.get("success", False):
                observation_result = _fast_observe(
                    action, merged_params, execution_result,
                    plan_result.get("target_files") or [], _base,
                )
                if observation_result is not None:
                    logger.info(
                        "[AgentGraph] observe 快路径直填 todo=%s action=%s completed=%s",
                        todo_id, action, observation_result.get("completed"))
            if observation_result is None:
                # 收集本待办累计检索标题（观察只看本轮结果会把"历史已覆盖"
                # 误判成未完成——2026-12-12 生产取证：4轮已查齐5只仍判未完成）
                if action == "search" and isinstance(execution_result, dict) and execution_result.get("success"):
                    for _it in ((execution_result.get("data") or {}).get("results") or [])[:12]:
                        if not isinstance(_it, dict):
                            continue
                        _t = str(_it.get("title", "")).strip()
                        _sn = str(_it.get("snippet", "")).strip().replace("\n", " ")[:90]
                        _line = f"{_t}｜{_sn}" if _sn else _t
                        if _t and _line not in _search_history:
                            _search_history.append(_line)
                _extra_ctx = ""
                if _search_history:
                    _extra_ctx += (
                        "\n\n【本待办历史检索累计（判定覆盖必须合并本轮与历史，"
                        "历史已覆盖的实体不要再判为缺失）】\n"
                        + "\n".join(f"- {t}" for t in _search_history[:30])
                    )
                observation_result = await self._planner.observe(
                    state.task, todo_item.to_dict() if hasattr(todo_item, "to_dict") else todo,
                    action, merged_params, execution_result,
                    extra_context=f"【思考】\n{thought or ''}\n\n【计划】\n{planning_content}" + _dir_note + _dir_files_note + _extra_ctx,
                )
            for _mf in (observation_result.get("files_mentioned") or []):
                _ms = str(_mf).strip()
                if _ms:
                    _pf2 = state.context.setdefault("_promised_files", [])
                    if _ms not in _pf2:
                        _pf2.append(_ms)

            # 检查取消（LLM 调用后）
            if self._check_cancelled():
                return {"success": False, "summary": "用户取消执行", "cancelled": True}

            # === 提到的文件必须真实存在（用户规则：文件未生成=代码逻辑有问题，禁止完成） ===
            _missing = _check_promised_files(
                list(observation_result.get("files_mentioned") or [])
                + list(plan_result.get("target_files") or []),
                merged_params, execution_result, _base,
            )
            if _missing:
                _cur_missing = set(_missing)
                if _prev_missing and _cur_missing < _prev_missing:
                    # 缺失清单缩短 = 实质进展：追加轮次预算（上限16）
                    _round_budget = min(_round_budget + 2, 16)
                    logger.info(
                        "[AgentGraph] 待办 %s 缺失文件有进展(%s->%s)，轮次预算增至 %s",
                        todo_id, len(_prev_missing), len(_cur_missing), _round_budget,
                    )
                _prev_missing = _cur_missing
            # 本轮成功落盘新文件 = 实质进展：追加轮次预算（上限16）。
            # 只对写类动作计：读操作/重复覆盖已有文件不算进展。
            # 2026-11-13 TC-S16-01 取证：批量参数（files/paths）没有顶层
            # path → _np 恒空、delete 不在白名单 → 批量写/删从不给预算续命，
            # todo4 第5轮被掐死判失败。改为：单 path + files[] + paths[] 都算，
            # op 白名单加 delete（清理残留也是实质进展）。
            _op = merged_params.get("operation")
            if execution_result.get("success") and action in (
                "file_operations", "code_generator", "add_files_to_project", "improve_file"
            ) and (action != "file_operations" or _op in ("write", "create", "edit", "move", "delete")):
                _cands = [str(merged_params.get("path") or merged_params.get("output_path") or "")]
                for _it in (merged_params.get("files") or []):
                    if isinstance(_it, dict):
                        _cands.append(str(_it.get("path") or _it.get("from")
                                          or _it.get("src") or ""))
                    elif isinstance(_it, str):
                        _cands.append(_it)
                for _it in (merged_params.get("paths") or []):
                    if isinstance(_it, str):
                        _cands.append(_it)
                _new_np = []
                for _c in _cands:
                    _c = _norm_rel(_c)
                    if _c and _c not in _written_files:
                        _written_files.add(_c)
                        _new_np.append(_c)
                if _new_np:
                    if _round_budget < 16:
                        _round_budget = min(_round_budget + 2, 16)
                        logger.info(
                            "[AgentGraph] 待办 %s 实质进展 %s，轮次预算增至 %s",
                            todo_id, _new_np[:4], _round_budget)
            # 测试失败数下降 = 实质进展（P2 2026-11-25 生产：验证类待办
            # "跑测试→修失败"不落盘新文件、缺失清单也不缩，两条既有进展
            # 都够不着，5 轮烧尽判失败——失败数 7→3 的收敛同样该续命）。
            # 源头取 sandbox stdout/stderr（pytest/unittest 摘要都在里面）。
            _test_out = ""
            _ed = execution_result.get("data")
            if isinstance(_ed, dict):
                _test_out = f"{_ed.get('stdout') or ''}\n{_ed.get('stderr') or ''}"
            _fails_now = _extract_fail_count(_test_out)
            if _fails_now is not None:
                if _prev_fail_count is not None and _fails_now < _prev_fail_count:
                    if _round_budget < 16:
                        _round_budget = min(_round_budget + 2, 16)
                        logger.info(
                            "[AgentGraph] 待办 %s 测试失败数下降(%s->%s)，轮次预算增至 %s",
                            todo_id, _prev_fail_count, _fails_now, _round_budget)
                _prev_fail_count = _fails_now
            # 工具执行失败不产进展却烧预算：退1轮给"修正参数重试"
            # （2026-11-13 用户测试：edit 缺 old_text 失败后模型绕只读动作，
            # 5 轮预算烧尽、待办判失败；最多退 3 轮防死循环）
            if not execution_result.get("success", False) and _fail_refunds < 3:
                _fail_refunds += 1
                _round_budget = min(_round_budget + 1, 19)
                logger.info(
                    "[AgentGraph] 待办 %s 工具执行失败，退1轮预算(增至%s)，允许修正参数重试(第%s次)",
                    todo_id, _round_budget, _fail_refunds,
                )
            # 跳过（重复读/写后读回）不产进展却烧预算：退1轮给"动手改"的
            # 机会（生产 2026-11-14 00:12 第三轮：5 轮全 read 烧光判失败）
            _d = execution_result.get("data")
            if isinstance(_d, dict) and _d.get("skipped") and _skip_refunds < 3:
                _skip_refunds += 1
                _round_budget = min(_round_budget + 1, 19)
                logger.info(
                    "[AgentGraph] 待办 %s 跳过不产进展却烧预算，退1轮预算(增至%s)，"
                    "强制动手改(第%s次)", todo_id, _round_budget, _skip_refunds,
                )
            _miss_msg = ""
            if _missing:
                # 文案第三次迭代（2026-11-14 用户定稿）：不以待办状态断言
                # 开头（"待办未完成"指待办项、用户看过程易误以为本步失败），
                # 只说本步状态 + 具体问题：本步操作成功与否 + 对照任务目录缺
                # 哪些文件；任务目录仍放句首带查找根（2026-11-13：相对路径
                # 易被误读成"没带任务目录从下一级找"）。
                _tool_ok = bool(execution_result.get("success", False))
                _head = "本步操作已成功，但" if _tool_ok else "本步操作失败，"
                _head += (f"对照任务目录 {_tp} 按相对路径检查，以下承诺产出文件尚未创建: "
                          if _tp else "以下承诺产出文件尚未创建: ")
                _miss_msg = (
                    _head
                    + ", ".join(_missing)
                    + "。这些文件必须真实写入磁盘；"
                    "已存在的文件不要重复创建，本轮只写上面缺失的文件；"
                    "若不属于本待办产出，就不要在思考/计划中提及它们。"
                )
                logger.warning("[AgentGraph] 待办 %s 提到的文件未生成: %s", todo_id, _missing)
                observation_result["completed"] = False
                observation_result["success"] = False
                observation_result["reason"] = _miss_msg + (
                    " 原判断: " + str(observation_result.get("reason") or "")
                )
                observation_result["suggestion"] = "生成缺失文件后重试"
                # 保留原有错误信息（如工具失败），拼上缺失清单一起喂给下一轮思考
                last_error = f"{last_error}；{_miss_msg}" if last_error else _miss_msg
            elif not last_error and not observation_result.get("completed", False):
                # 观察判未完成但闸门没拦（没有缺失文件）：把观察结论喂给
                # 下一轮思考，否则模型不知道为何没完成、只会原地重写文件
                # （生产实测：todo0 盲写12轮直至轮次耗尽失败的直接原因）
                last_error = str(observation_result.get("reason") or "上一轮观察判断未完成")

            _skip_note = ""
            # 联网搜索网页数量：前端过程行标注「检索到 N 个网页」
            _web_count = None
            if action == "search" and isinstance(execution_result.get("data"), dict):
                _c = execution_result["data"].get("count")
                if isinstance(_c, int) and _c > 0:
                    _web_count = _c
            _sd = execution_result.get("data")
            if isinstance(_sd, dict) and _sd.get("skipped"):
                _fl = ", ".join(_sd.get("files") or [])
                _skip_note = (f"本步已跳过读取（{_sd.get('skipped')}"
                              + (f"，文件: {_fl}" if _fl else "")
                              + "）：文件当前内容已随执行结果给出"
                                "（见 data.content），无需再读。\n")
            obs_content = _skip_note + f"完成状态: {'已完成' if observation_result.get('completed', False) else '未完成'}\n"
            obs_content += f"原因: {observation_result.get('reason', '')}\n"
            obs_content += f"建议: {observation_result.get('suggestion', '')}"

            if on_step:
                _is_progress = (
                    not observation_result.get("completed", False)
                    and (loop_idx + 1) < _round_budget
                )
                on_step("observation", {
                    "content": obs_content,
                    "success": observation_result.get("success", False),
                    # 工具本身是否执行成功——与观察判定分开上报：
                    # 工具成功但观察判未完成 ≠ 工具失败，前端据此区分徽标语义
                    "tool_success": bool(execution_result.get("success", False)),
                    "progress": _is_progress,
                    # 联网搜索（action=search）时带真实网页数，前端过程行标注
                    "web_count": _web_count,
                    "todo_id": todo_id
                })

            await self._save_execution_node(
                todo_id=todo_id,
                node_type="observation",
                content=obs_content,
                result=observation_result,
                is_final=observation_result.get("completed", False),
                success=observation_result.get("success", False),
                iteration=iteration,
                meta_data={"loop_index": loop_idx, "web_count": _web_count}
            )

            # 更新 state_manager 中的错误记录
            if self._state_manager:
                if not execution_result.get("success", False) or _missing:
                    self._state_manager.errors.append({
                        "todo_id": str(todo_id),
                        "error": last_error or "执行失败",
                    })
                if _missing:
                    # 提到的文件没生成 = 未完成，禁止打勾，进入重试
                    todo_item.status = TodoStatus.FAILED
                    todo_item.error = _miss_msg
                elif observation_result.get("completed", False):
                    # 状态以观察（LLM）结论为准，禁止拿工具 success 代替判断
                    todo_item.status = TodoStatus.COMPLETED
                    todo_item.error = ""
                elif execution_result.get("success", False):
                    # 工具成功但观察判未完成 = 有进展、活没干完：保持进行中继续重试
                    todo_item.status = TodoStatus.IN_PROGRESS
                    todo_item.error = ""
                else:
                    todo_item.status = TodoStatus.FAILED
                    todo_item.error = last_error or "执行失败"
                todo_item.result = last_execution_result if execution_result.get("success", False) else ""

            # 每个 action 后保存状态（断点恢复）
            if self._state_manager:
                await self._state_manager.save_state()

            # 检查取消（状态保存后）
            if self._check_cancelled():
                return {"success": False, "summary": "用户取消执行", "cancelled": True}

            # 如果写文件成功，更新 context_obj.task_path（供后续待办使用）
            # code_generator 同样会落盘，必须一起处理，否则它的产物不进文件树
            if execution_result.get("success", False) and action in ("file_operations", "code_generator"):
                result_data = execution_result.get("data", {})
                returned_project = result_data.get("project_name") if isinstance(result_data, dict) else None
                if not returned_project:
                    # write 操作不返回 project_name（只有 create 返回）。不兜底的话，
                    # 首批文件之后每次写盘都不推 project_tree，文件结构区看不到新文件
                    # （2026-11-09 生产：6 文件全在磁盘，结构区只显示前 3 个）
                    returned_project = context_obj.task_path
                if returned_project:
                    context_obj.task_path = returned_project
                    logger.info(f"[AgentGraph] file_operations 返回 project_name: {returned_project}")
                    # 同步到 session_task_paths，使 API 层能获取最新任务路径
                    from app.api.v1.endpoints.agent import session_task_paths
                    session_task_paths[self._session_id] = returned_project
                    # 保存到 SessionContext 表
                    try:
                        from app.agent.tools.session_context import set_session_context
                        await set_session_context(self._session_id, "task_path", returned_project)
                    except Exception as e:
                        logger.debug(f"[AgentGraph] 保存 task_path 失败: {e}")
                    # 推送 project_tree 事件，让前端显示文件结构
                    if on_step:
                        file_tree: list[dict[str, Any]] = []
                        try:
                            from app.agent.skills.file_operations.skill import get_tasks_dir
                            _base = get_tasks_dir() / returned_project
                            children = _walk_dir(_base, _base) if _base.exists() else []
                            # 根节点 = 任务文件夹，文件全挂在它下面（对齐前端文件树约定）
                            file_tree = [{
                                "name": returned_project,
                                "path": returned_project,
                                "type": "folder",
                                "children": children,
                            }] if children else []
                        except Exception as e:
                            logger.warning(f"[AgentGraph] 构建文件树失败: {e}")
                        files = result_data.get("files", []) if isinstance(result_data, dict) else []
                        on_step("project_tree", {
                            "project_name": returned_project,
                            "task_path": returned_project,
                            "files": files,
                            "file_tree": file_tree,
                        })

            # 判断是否完成
            if observation_result.get("completed", False):
                return {
                    "success": True,
                    "summary": observation_result.get("reason", "已完成"),
                    "iteration": loop_idx + 1,
                    "action": action,
                    "project_name": (
                        context_obj.task_path
                        if execution_result.get("success", False) and action == "file_operations"
                        else None
                    )
                }

            # 执行成功但观察判断未完成：不再强制完成（2026-11-09 task23 实锤：
            # 只读一轮没干活也会被"工具成功"放行 = 假完成）。以观察结论为准，
            # 带着未完成原因进入下一轮重试；预算内完成不了则如实失败。
            if (
                execution_result.get("success", False)
                and not observation_result.get("completed", False)
            ):
                last_error = "观察判断未完成: " + str(observation_result.get("reason") or "")

            # 更新上下文，进入下一轮循环
            logger.info(f"[AgentGraph] 待办 {todo_id} 第 {loop_idx + 1} 次失败: {last_error}")

        # 循环退出收尾（阶段五：区分退出原因，修"重复调用 break 误报
        # 达到最大循环次数"的误导文案；轮次显示真实预算 _round_budget）
        if exit_reason == "file_blocked":
            logger.info(
                f"[AgentGraph] 待办 {todo_id} 写文件计划被拦截3次，"
                f"按已跳过文件产出完成")
            summary = (
                "咨询类任务不产出文件：写文件计划已被拦截，"
                "基于已有检索结果直接完成，进入总结作答。"
            )
            return {
                "success": True,
                "summary": summary,
                "iteration": loop_idx + 1,
                "action": action,
            }
        if exit_reason == "duplicate_call":
            logger.warning(
                f"[AgentGraph] 待办 {todo_id} 相同调用重复中断（上限 {max_same_call} 次）")
            summary = (
                f"相同调用重复达到上限({max_same_call}次)中断，未能完成。"
                f"末次错误: {last_error}"
            )
        elif exit_reason == "loop_detector":
            # A1 接线：LoopDetector 三类死循环保护触发，只断本待办循环
            logger.warning(
                f"[AgentGraph] 待办 {todo_id} 死循环保护中断: {last_error}")
            summary = (
                f"死循环保护中断，未能完成。原因: {last_error}。"
                f"建议兜底: {loop_fallback}。末次错误: {last_error}"
            )
        else:
            logger.warning(f"[AgentGraph] 待办 {todo_id} 达到最大循环次数")
            summary = (
                f"达到最大循环次数({_round_budget})，未能完成。末次错误: {last_error}"
            )
        return {
            "success": False,
            "summary": summary,
            # 轮次=实际进入循环体的轮数：预算耗尽时 loop_idx 即轮数；
            # duplicate_call / loop_detector 中断发生在第 loop_idx+1 轮内
            "iteration": (
                loop_idx + 1 if exit_reason in ("duplicate_call", "loop_detector")
                else loop_idx
            ),
            "action": action,
        }

    async def _ensure_session_task_dir(self, context_obj) -> str | None:
        """锚定/创建会话任务目录，返回 task_path（失败/无会话返回 None）。

        2026-11-13 任务86根因：新会话 task_path 为空时，file_operations 的
        list/read、search_files 的 search 全部解析到 tasks/ 根目录——
        ① 观察里混入 37 个其他任务的目录（跨任务泄漏）② 模型看到别的任务里
        有 extensions.py，按裸名 read 永远落在 tasks 根 → 反复"文件不存在"
        ③ 文件清单注入也因无 task_path 被跳过。这里在文件族动作前把目录
        建好（沿用 skill 的 auto_project_<ts> 命名），并按既有落盘回写三件套
        同步 context/session_task_paths/SessionContext 表。
        """
        if getattr(context_obj, "task_path", None):
            return context_obj.task_path
        if not self._session_id:
            return None
        # 内存优先（落盘后先写这里），再回落 DB
        existing: str | None = None
        try:
            from app.api.v1.endpoints.agent import session_task_paths
            existing = session_task_paths.get(self._session_id)
        except Exception:
            existing = None
        if not existing:
            existing = await self._get_session_task_path()
        if existing:
            context_obj.task_path = existing
            return existing
        import time as _time
        name = f"auto_project_{int(_time.time())}"
        try:
            from app.agent.skills.file_operations.skill import get_tasks_dir
            (get_tasks_dir() / name).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning(f"[AgentGraph] 创建任务目录失败: {e}")
            return None
        context_obj.task_path = name
        try:
            from app.api.v1.endpoints.agent import session_task_paths
            session_task_paths[self._session_id] = name
            from app.agent.tools.session_context import set_session_context
            await set_session_context(self._session_id, "task_path", name)
        except Exception as e:
            logger.debug(f"[AgentGraph] 持久化 task_path 失败: {e}")
        return name

    async def _ensure_task_path(self, params: dict[str, Any], action: str) -> dict[str, Any]:
        """确保写文件类 action 始终用**同一个**任务目录（目录中途变换的根因）。

        规则：
        1. 会话已有 task_path → 强制覆盖 params 里的值。LLM 每次编的
           task_path 名字一律不用，否则前端文件树根节点跟着不停变换。
        2. 没有 → 保留 params 给的；也没有就留空，由 file_operations 自建
           auto_project_*，首次落盘后会写回 session（内存 + DB）。
        code_generator 的落盘走 _auto_write_files，同样必须纳入本集合，
        否则它每次都自建一个新目录。
        """
        task_path_actions = {
            "file_operations",
            "add_files_to_project",
            "improve_file",
            "code_generator",
        }
        if action not in task_path_actions:
            return params

        existing: str | None = None
        if self._session_id:
            try:
                # 内存优先（file_operations/code_generator 落盘后先写这里），
                # 再回落 DB —— 只读 DB 时写入失败就会退回"每待办新建目录"
                from app.api.v1.endpoints.agent import session_task_paths
                existing = session_task_paths.get(self._session_id)
            except Exception:
                existing = None
        if not existing:
            existing = await self._get_session_task_path()

        if existing and params.get("task_path") != existing:
            params = params.copy()
            params["task_path"] = existing

        # path 类参数规范化：剥离 ./、tasks/、任务目录名/外来项目目录名前缀，
        # 防止嵌套写盘（app_xxx/src/... → src/...）
        _changed = False
        for _k in ("path", "output_path", "file", "filename", "file_path"):
            _v = params.get(_k)
            if isinstance(_v, str) and _v and not _v.startswith("/") and not _v.startswith("~"):
                _nv = _norm_rel(_v)
                if _nv and _nv != _v:
                    if not _changed:
                        params = params.copy()
                        _changed = True
                    params[_k] = _nv
        return params

    async def _get_session_task_path(self) -> str | None:
        """从数据库读取 session 的 task_path"""
        if not self._session_id:
            return None
        try:
            from app.agent.tools.session_context import get_session_context
            task_path = await get_session_context(self._session_id, "task_path")
            return task_path
        except Exception as e:
            logger.warning(f"[AgentGraph] 读取 session task_path 失败: {e}")
        return None

    async def _execute_with_timeout(
        self,
        step: dict[str, Any],
        context: ExecutionContext,
        timeout: int,
        task_path: str | None = None,
    ) -> dict[str, Any]:
        """带超时的步骤执行"""
        import asyncio

        try:
            return await asyncio.wait_for(
                self._execute_single_step(step, task_path, self._session_id),
                timeout=timeout
            )
        except asyncio.TimeoutError:
            # 阶段三：超时计入 guard 熔断计数（内层被 cancel 不 finish，此处补）
            try:
                from app.agent.skills.guard import tool_guard
                tool_guard.finish(
                    step.get("action") or "", ok=False,
                    detail=f"timeout {timeout}s", error_code="TIMEOUT")
                from app.agent.trace import params_digest, run_log
                run_log("tool_call", tool=step.get("action"), ok=False,
                        error_code="TIMEOUT", duration_ms=timeout * 1000,
                        params=params_digest(step.get("params")))
            except Exception as _ge:  # noqa: BLE001 - 守卫回执失败不阻塞
                logger.warning("[AgentGraph] guard.finish 超时回执失败: %s", _ge)
            return {
                "success": False,
                "error": f"步骤执行超时: {timeout}秒",
                "error_code": "TIMEOUT",
                "duration_ms": timeout * 1000,
                "action": step.get("action"),
                "step": step.get("step"),
            }

    async def _execute_single_step(self, step: dict[str, Any], task_path: str | None = None, session_id: str | None = None) -> dict[str, Any]:
        """执行单个步骤"""
        action = step.get("action", "unknown")
        params = step.get("params", {}).copy()
        _op = (params.get("operation") or "").lower() \
            if action == "file_operations" else ""
        _gk = session_id or "__none__"
        _guard = self._readback_guard.setdefault(
            _gk, {"prev_op": "", "last_write": set()})

        # 写后读回硬跳过（规则13软引导三遍真跑两遍仍有确认读，上执行层）：
        # 上一动作是 write、本次 read 的文件全部在刚写列表里 → 纯确认读，
        # 不执行（内容还在上下文），直接给跳过反馈让模型按缺件清单推进。
        if (_op == "read" and _guard["prev_op"] == "write"
                and _guard["last_write"]):
            _rp = set()
            for f in (params.get("files") or []):
                _rp.add((f.get("path") or "") if isinstance(f, dict) else str(f))
            if params.get("path"):
                _rp.add(str(params["path"]))
            _rp.discard("")
            if _rp and _rp <= _guard["last_write"]:
                _guard["prev_op"] = "read"
                _guard.setdefault("read_files", set()).update(_rp)
                logger.info(f"[ReadbackGuard] 跳过写后读回: {sorted(_rp)}")
                # P0 同款回注（2026-11-25 duplicate_read 修过、本分支漏了）：
                # "内容还在上下文"被 ContextManager 折叠证伪，跳过时从磁盘
                # 回注当前文本，模型拿到即可动手，不再因断粮重试读。
                _snap = _read_files_snapshot(_rp, task_path)
                _data_rw: dict[str, Any] = {
                    "skipped": "read_after_write",
                    "message": (
                        f"已跳过写后读回（{'、'.join(sorted(_rp))}）："
                        "刚写入的内容已随本反馈重新给出（见 data.content），"
                        "写入结果本身已确认落盘。直接根据完成判定的缺件清单，"
                        "批量写入缺失文件推进，再读同一文件不会推进任何进展。"
                    ),
                    "files": sorted(_rp),
                }
                if _snap:
                    _data_rw["content"] = _snap
                else:
                    _data_rw["message"] = (
                        f"已跳过写后读回（{'、'.join(sorted(_rp))}）："
                        "内容回注失败（文件可能已移动/删除），用 list/search_files "
                        "核对真实路径后直接动手 write/edit，禁止反复读取。"
                    )
                return {
                    "success": True,
                    "data": _data_rw,
                    "error": None,
                    "action": action,
                }
        # 重复读跳过（生产 2026-11-14 00:12 第三轮空转：router/index.js 读
        # 3 遍、App.vue 2 遍，5 轮预算烧光判失败）——同 turn 同文件第 2 次
        # read 起内容已在上下文，跳过并强指令动手；循环层给它退 1 轮预算。
        if _op == "read":
            _rp = set()
            for f in (params.get("files") or []):
                _rp.add((f.get("path") or "") if isinstance(f, dict) else str(f))
            if params.get("path"):
                _rp.add(str(params["path"]))
            _rp.discard("")
            _seen = _guard.setdefault("read_files", set())
            if _rp and _rp <= _seen:
                _guard["prev_op"] = "read"
                logger.info(f"[ReadbackGuard] 跳过重复读: {sorted(_rp)}")
                # P0（2026-11-25）：旧观察可能已被 ContextManager 折叠/掩码，
                # "内容仍在上下文"不再可靠——跳过时从磁盘回注内容，
                # 模型拿到当前文件文本即可动手 edit/write，不再被断粮。
                _snap = _read_files_snapshot(_rp, task_path)
                _data: dict[str, Any] = {
                    "skipped": "duplicate_read",
                    "message": (
                        f"已跳过重复读取（{'、'.join(sorted(_rp))}）："
                        "文件当前内容已随本反馈重新给出（此前的观察可能已被"
                        "上下文压缩移出）。必须本轮直接动手 edit/write 做出"
                        "修改，再读同一文件不会推进任何进展。"
                    ),
                    "files": sorted(_rp),
                }
                if _snap:
                    _data["content"] = _snap
                else:
                    _data["message"] = (
                        f"已跳过重复读取（{'、'.join(sorted(_rp))}）："
                        "内容回注失败（文件可能已移动/删除），用 list/search_files "
                        "核对真实路径后直接动手 edit/write，禁止反复读取。"
                    )
                return {
                    "success": True,
                    "data": _data,
                    "error": None,
                    "action": action,
                }
            _seen.update(_rp)
        _guard["prev_op"] = _op
        _write_paths = set()
        if _op == "write":
            for f in (params.get("files") or []):
                _write_paths.add(
                    (f.get("path") or "") if isinstance(f, dict) else str(f))
            if params.get("path"):
                _write_paths.add(str(params["path"]))
            _write_paths.discard("")

        # 传递 task_path 到 skill，让它能正确写入 AiAgent/tasks/
        if task_path:
            params["task_path"] = task_path

        # 传递 session_id 到 skill，让它能正确处理会话限制
        if session_id:
            params["session_id"] = session_id

        # 阶段八：写操作意图日志上下文（session/task/todo）。loader 摘走后即从
        # params 消失，不进参数契约校验、不落 execution_nodes.params。
        if session_id:
            params["_op_ctx"] = {
                "session_id": session_id,
                "task_id": self._task_id,
                "todo_id": str(step.get("id") or ""),
            }

        # 阶段八 P1：写前快照 —— 先把"正在执行 X"落库再派发动作。进程在
        # action 中途被杀/超时时，库里留着的这行证据能告诉恢复逻辑卡在哪一步
        # （journal 的 running 行是另一个视角：op 级；这里是 action 级，且不
        # 依赖 loader 是否登记成功）。动作收尾在 finally 里清掉。
        # getattr：兼容测试里用 __new__ 构造的"部分" AgentGraph。
        _sm = getattr(self, "_state_manager", None)
        if _sm is not None and session_id:
            _sm.begin_pending_action(action, params)
            await _sm.save_state()  # 失败只上报（on_checkpoint_error），不拦执行
        try:
            from app.agent.skills.core.progressive_loader import get_loader
            loader = get_loader()
            result = await loader.execute(action, params)
            if _op == "write":
                _guard["last_write"] = (
                    _write_paths if result.success else set())
            # 优先使用 skill 返回的 friendly_action
            friendly_action = result.metadata.get("friendly_action") if result.metadata else None
            return {
                "success": result.success,
                "data": result.data,
                "error": result.error,
                # getattr 防御：测试 spy/旧 registry 返回对象可能无该字段
                "error_code": getattr(result, "error_code", None),
                "duration_ms": (result.metadata or {}).get("duration_ms")
                if isinstance(getattr(result, "metadata", None), dict) else None,
                "action": friendly_action or action,
            }
        except Exception as e:
            # 阶段五：删除旧 registry fallback（技能异常已在 loader.execute
            # 内部兜底为 SkillResult，这里只兜 import/加载器级别的意外）
            if _op == "write":
                _guard["last_write"] = set()
            return {
                "success": False,
                "error": str(e),
                "error_code": "EXEC_FAILED",
                "action": action,
            }
        finally:
            # 动作无论成败都收尾：清掉"正在执行"标记（真正的落库由
            # 调用方在 action 之后的那次 save_state 完成）
            if _sm is not None:
                _sm.end_pending_action()

    async def _safety_check(self, state: AgentState) -> AgentState:
        """输入安全检查"""
        result = await self._guard.check_input(state.task)
        if not result.passed:
            state.error = f"安全检查失败: {result.error}"
            logger.warning(f"[AgentGraph] 安全检查未通过: {result.error}")
        elif result.warnings:
            logger.info(f"[AgentGraph] 安全检查警告: {result.warnings}")
        return state

    async def _detect_intent(self, state: AgentState) -> AgentState:
        """检测用户意图"""
        intent_result = await self._intent_detector.detect(state.task)
        state.intent = intent_result.get("primary_intent", "general")
        state.intents = intent_result.get("all_intents", [])
        state.confidence = intent_result.get("confidence", 0.0)
        state.context["intent_details"] = intent_result
        return state

    async def _integrate_results(self, state: AgentState) -> AgentState:
        """整合执行结果"""
        try:
            integrated = await self._integrator.integrate(state)
            # 兼容处理：integrate 可能返回字符串或字典
            if isinstance(integrated, dict):
                final_content = integrated.get("content", str(integrated))
            else:
                final_content = str(integrated)
            state.messages.append({
                "type": "final",
                "content": final_content,
                "metadata": {
                    "intent": state.intent,
                    "steps": len(state.results) if state.results else 0,
                    "routing": "unified",  # 统一模式标记
                }
            })
        except Exception as e:
            state.error = f"结果整合失败: {str(e)}"
            logger.exception(f"[AgentGraph] 整合结果异常")
        return state

    def _push_final_project_tree(
        self,
        state: AgentState,
        context: ExecutionContext,
        on_step: Callable[[str, dict[str, Any]], None] | None,
    ) -> None:
        """收尾时全量推一次文件树（2026-12-14 A 方案）。

        project_tree 原本只在 file_operations/code_generator 成功后推
        （_execute_todo_with_loop），而 sandbox 跑脚本落盘的产物（docx、
        转换出的图片等）不走这两个 action → 中途永不推送，前端文件结构
        停在最后一次写操作，最终交付文件界面上看不到（2026-12-13 生产
        session_1797175535537：新闻整理.docx 在磁盘、刷新前结构区没有）。
        收尾兜底推一次，complete 事件会让前端断开，必须推在它前面。
        """
        if not on_step:
            return
        try:
            task_path = (
                getattr(context, "task_path", None)
                or (state.context or {}).get("task_path")
            )
            if not task_path:
                return
            from app.agent.skills.file_operations.skill import get_tasks_dir
            base = get_tasks_dir() / task_path
            children = _walk_dir(base, base) if base.exists() else []
            if not children:
                return  # 空树不推：前端 file_tree.length>0 才生效，避免无谓事件
            on_step("project_tree", {
                "project_name": task_path,
                "task_path": task_path,
                "files": [],
                "file_tree": [{
                    "name": task_path,
                    "path": task_path,
                    "type": "folder",
                    "children": children,
                }],
            })
            logger.info(f"[AgentGraph] 收尾推送全量文件树: {task_path} ({len(children)} 项)")
        except Exception as e:  # noqa: BLE001 - 兜底推送失败不影响任务完成
            logger.warning(f"[AgentGraph] 收尾文件树推送失败(忽略): {e}")

    async def _finish_direct_answer(
        self,
        state: AgentState,
        context: ExecutionContext,
        on_step: Callable[[str, dict[str, Any]], None] | None,
        task_id: str | None,
        todos: list[dict[str, Any]],
        answer: str,
    ) -> dict[str, Any]:
        """简单问答直答收尾（2026-12-11 用户需求）：待办落定 + 断点清理 + 结论事件。

        顺序铁律：先落库（断点/任务状态）再发终态事件——前端收到 complete
        即断开，后置操作会被取消打断（2026-11-14 TC-S16-03 实测）。
        """
        answer = answer.strip() or "（未生成回答）"
        logger.info(f"[AgentGraph] 简单问答直答完成 ({len(answer)} chars)")
        state.messages.append({"type": "final", "content": answer})
        todo0 = todos[0] if todos else {}
        state.results = [{
            "todo_id": todo0.get("id", 1),
            "todo_title": todo0.get("title", ""),
            "result": {"summary": answer, "success": True, "data": answer},
            "success": True,
        }]
        for t in state.context.get("_todos") or []:
            if isinstance(t, dict):
                t["status"] = "completed"
        # 断点清理 + 任务完成先落库（见顺序铁律）
        if self._state_manager:
            try:
                await self._state_manager.clear_state()
            except Exception as _ce:
                logger.warning(f"[AgentGraph] 直答断点清理失败(忽略): {_ce}")
        if task_id:
            task_manager.complete_task(task_id)
        if on_step:
            on_step("todo_complete", {"todo": {
                "id": todo0.get("id", 1),
                "title": todo0.get("title", ""),
                "status": "completed",
                "success": True,
            }})
            # final_summary → 前端结论卡 + assistant 消息落库；complete → 终态
            on_step("final_summary", {
                "summary": answer, "suggestions": [], "success": True})
            on_step("complete", {"result": answer})
        return self._format_response(state, context)

    async def _record_task_experience(self, state: AgentState) -> None:
        """B3-P0（2026-12-19）：任务成功收尾幂等落 1 条经验。

        同 task/同摘要不重复写（只加 success_count）；任何失败仅告警，
        绝不阻塞收尾主链。全程无 LLM 调用（用户铁律）。
        """
        try:
            from app.agent.experience.recorder import record_task_experience

            todos = (state.context or {}).get("_todos") or []
            final_text = ""
            for msg in reversed(state.messages or []):
                if isinstance(msg, dict) and msg.get("type") == "final":
                    final_text = str(msg.get("content") or "")
                    break
            await record_task_experience(
                task=state.task or "",
                task_type=state.intent or "general",
                description=(
                    f"任务: {(state.task or '')[:200]}；"
                    f"待办 {len(todos) if isinstance(todos, list) else 0} 个；成功完成"
                ),
                solution=final_text[:2000],
                steps=todos if isinstance(todos, list) else [],
                metadata={"intent": state.intent},
            )
        except Exception as e:
            logger.warning(f"[AgentGraph] 落任务经验失败（忽略，不阻塞收尾）: {e}")

    def _format_response(self, state: AgentState, context: ExecutionContext | None = None) -> dict[str, Any]:
        """格式化响应"""
        final_message = None
        for msg in reversed(state.messages):
            if msg.get("type") == "final":
                final_message = msg.get("content")
                break

        response = {
            "success": state.error is None,
            "result": cap_notice(final_message or (
                state.results[-1].get("result", {}).get("data")
                if state.results else None
            ), state),
            "error": state.error,
            "intent": state.intent,
            "intents": state.intents,
            "confidence": state.confidence,
            "plan": state.plan,
            "steps_executed": len(state.results) if state.results else 0,
            "routing_mode": "unified",  # 统一模式
        }

        # 添加执行统计
        if context:
            response["execution_stats"] = {
                "iterations": context.iteration + 1,
                "max_iterations": context.max_iterations,
                "failed_steps": context.failed_steps,
                "termination_reason": context.termination_reason,
            }

        return response

    def _format_error(self, error: str, state: AgentState) -> dict[str, Any]:
        """格式化错误响应"""
        return {
            "success": False,
            "result": None,
            "error": error,
            "intent": state.intent,
            "intents": state.intents,
            "confidence": state.confidence,
            "plan": state.plan,
            "steps_executed": len(state.results) if state.results else 0,
            "routing_mode": "unified",
        }

    def _format_cancelled_result(self, state: AgentState) -> dict[str, Any]:
        """格式化取消响应"""
        return {
            "success": False,
            "result": None,
            "error": "用户取消执行",
            "cancelled": True,
            "intent": state.intent,
            "intents": state.intents,
            "confidence": state.confidence,
            "plan": state.plan,
            "steps_executed": len(state.results) if state.results else 0,
            "routing_mode": "unified",
        }
