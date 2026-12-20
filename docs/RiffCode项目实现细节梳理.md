# RiffCode 项目实现细节梳理（讨论稿）

> 仓库：`AiAgent_backend_langgraph`（RiffCode 智能体后端，:8000；姊妹后端 AutoGen 不在本篇范围）
> 整理时间：2026-12-17｜HEAD = `a487b01`（**工作区另有 23 改 + 11 新文件未提交**，本稿含这部分）
> 依据：仓库代码实测（每条尽量给 `文件:行号` 或可复现 grep）+ `docs/` + `README_CONTEXT.md` + `tests/TESTCASES.md`
> 本文档为完整合并版：正文 11 章为总览与结论，文末附录 A–E 为逐项代码级取证细节（全部带 `文件:行号`）。
>
> **口径声明**：文档自述与代码冲突处一律以代码为准并标出；已亲自复核的项标 ✅，其余按行号可复现，未跑测的标『未验证』。

---

## 0. 一页速览

| 维度 | 现状 |
|---|---|
| 定位 | 自然语言任务 → 意图识别 → 规划/执行/重规划循环 → 技能真实读写文件与调工具 → SSE 流式回传 |
| 技术栈 | FastAPI + uvicorn；PostgreSQL(asyncpg) + Redis + Alembic；8 家 LLM Provider 统一工厂 + cost/quality/balance 三策略路由 |
| 编排 | **手写命令式主循环**（`main_graph.py` 2957 行）；真正进生产链路的只有 `AgentGraph` + `SupervisorGraph` |
| 上下文 | 可插拔 ContextManager：三钩子、128K 预算、step 级 masking、turn 级压缩、按 `external_ref` 恢复 |
| 工具层 | Harness 化：9/9 注册中心 + ToolGuard 五道关卡 + 13 个结构化 error_code + 熔断半开冷却 + 瞬态重试 + 热插拔 |
| 安全 | input_guard 入口、output_guard 出口掩码、restricted 沙箱（**无 Docker**）、路径锚定、stage/risk 白名单 |
| 质量 | 双门禁：`run_golden.py`（函数级回归）+ `run_eval.py` LLM-as-judge（任务级质量） |
| 可观测 | loguru(request_id/[LLM] 打点) + `execution_nodes` 落库 + JSONL run 日志 + SSE `context_usage` 四轨 |
| 测试 | `TESTCASES.md` 17 场景、130 条 TC；最新记录 `golden --fast` 455 passed（2026-12-10，TC-S16-19） |

**三个认知点（均已实测）**：
1. 项目名叫 LangGraph 后端，但 `app/` 内**没有任何 `langgraph`/`langchain` import**——编排是手写循环；`pyproject.toml` 仍声明 `langgraph/langchain/tenacity`（零引用）。
2. `docs/harness-engineering-interview.md` 里"LoopDetector 三类死循环检测"是卖点话术，**代码里检测器只被实例化、从未被调用**（见 §5.3，✅ 已复核）。
3. SSE 事件实际 **17 种**，`api-spec.yaml`/`overview.md` 写 16 种（漏 `checkpoint_error`）。

---

## 1. 上下文管理（ContextManager）

> 主文档：根 `README_CONTEXT.md`、`docs/context-management-code-map.md`。

### 1.1 两级抽象与三钩子

- **turn** = `AgentGraph.execute()` 一次调用；**step** = 一次 `plan(含思考，2026-12-09 起 think+plan 合并为单次 LLM 调用) → execute → observe`。
- ContextManager 每 turn 新建（`main_graph.py:880-897`，失败降级 None），挂三个钩子：

| 钩子 | 位置 | 职责 |
|---|---|---|
| hook1 `on_step_start` | 组 `thought_context` 后、`plan_action_with_feedback()` 前 | 按预算**重建**本 step 上下文：去重 → 补算向量 → 触发词/向量召回 → HEAD/MIDDLE/TAIL 重排组装 → `BuildResult.prompt` |
| hook2 `on_observation` | `last_error` 算出后 | 登记新观察（`content[:4000]`；单条 >40000 字符先截断存档留 ref）+ 预算记账 + step 级 masking |
| hook3 `on_turn_end` | `execute()` 的 `finally` | **全量压缩/轨迹折叠的唯一入口** |

### 1.2 三条铁律（代码注释与 README 明示）

1. 每个钩子都包 `try/except`——**上下文失败只降级、绝不阻塞任务**；
2. step 级只允许 masking/索引化，**全量压缩只发生在 hook3**（执行中途不做全量淘汰，防半压缩状态）；
3. 任何被移除的内容必须 `store.put()` 挂 `external_ref` 可恢复（或 pinned）——**淘汰 ≠ 删除**。

### 1.3 关键机制

- **重建式上下文**：每 step 按 token 预算从 `items` 字典重组，不是累积历史；两态 `INDEX_ONLY`（只进 omitted、不占 token、不预加载 JIT）↔ `LOADED`。
- **保护规则**（`context/masking.py`）：系统提示/约束/原始请求/当前任务与 `pinned` 永不动；最近 `protect_recent_steps=2` 步不动；当前 step 未消费的 pending_obs 绝对不动；被未完成 Action 依赖的观察不动。
- **Masking 占位符**：保留 tool/params 摘要/token 数/一行结果，占位 ≈ 全文 1/10（保底 20）；`critical_tools`（read_file/write_file/sandbox）只降为一行摘要。
- **多信号评分**（`context/scoring.py`）：相似 0.4 + 新近 0.3（半衰期 5 step）+ 频率 0.2 + 大小惩罚 0.1；话题切换时相似↑频率↓；可解释 `ScoreBreakdown`。
- **分层召回**（`context/recall.py`）：① 触发词快层 → ② 向量阈值层（**只有存在索引态候选才算 query 向量**，内存余弦 ≥0.5 取 top-5 JIT，零网络）→ ③ LLM 判定层（**只有占位、未实现**，见 §8/§11）。向量层 `ZhipuEmbedder`（智谱 embedding-3，2048 维，同步 httpx，失败返回 None 优雅跳过）。
- **压缩分层降级**（仅 turn 后）：summary 级（summarizer 默认确定性一行、不调 LLM）→ metadata 级（整项出上下文留索引+引用），压回 `target_ratio`；turn 内 step >10 触发轨迹折叠。
- **预算校准**：tiktoken 估算 ↔ `calibrate(actual, estimated)` 钩子（**已留未接线**，`factory.py:203-209` 每次真实 usage 会调它，实际比例修正链路见附录 B 计费口径）。

### 1.4 配置（`app/core/config.py` → `build_context_config()`，全可配）

| 字段 | 默认 | 语义 |
|---|---|---|
| `context_max_tokens` | 128000 | 预算（对齐 deepseek-chat 128K，**上限=触发点**杜绝 400） |
| `context_compress_trigger_ratio` | 1.0 | 用满才触发压缩 |
| `context_compress_target_ratio` | 0.5 | 压回 50% |
| `context_protect_recent_steps` | 2 | 最近 N step 保护 |
| `context_turn_compress_min_steps` | 10 | 超此值轨迹折叠 |
| `context_external_store` | memory | `memory` \| `pgsaver`（**pgsaver 未注册且 API 不匹配，见 §11**） |
| `context_recall_enabled/mode` | True / `trigger+vector` | 召回开关与分层 |
| `context_similarity_threshold` | 0.5 | 余弦阈值 |
| `obs_full_chars` | 40000 | 单条观察字符上限 |

### 1.5 双口径计量（对账）

- `used` = 单请求真实峰值（跨轮 floor 续读）→ 水位与压缩触发；
- `billed_in/out/cost` = 会话累计（KV 基数 + 本 turn，不归零）→ 与 DeepSeek 后台账单对账；
- 两者刻意不同源不同口径，KV 带 `cc_ver` 版本兼容读取；SSE `context_usage` 推前端（`main_graph.py:1768-1777` step 级、`:1200-1222` turn 收尾）。

### 1.6 可解释与测试

`BuildResult`(used/omitted/masked/recall/reasons)、`CompressResult`(reason/saved/offloaded/folded/decisions)、`decisions_log()`、日志 `[CtxMgr] step=N used=…`；`tests/test_context/` 覆盖规范 9 个必测用例 + 150K 预算 + embedding mock。

---

## 2. 工具调用（工具层 Harness）

> 计划与执行记录：`docs/plans/tool-harness-upgrade.md`（七阶段全部交付）+ `docs/plans/current-sprint.md` §G/§H。

### 2.1 技能体系与渐进加载（`app/agent/skills/core/progressive_loader.py`，1010 行）

- 9 个技能（`SKILL.md + skill.py`）：code_generator / data_processor / file_operations / general_response / http_client / notification / sandbox / search / search_files。
- **三级渐进加载**：`bootstrap()` 只解析 YAML frontmatter 建轻量索引 → `get_full_content()` 按需读全文（带缓存）→ `execute()` 执行时才动态导入 `skill.py`（mtime 变更即 `importlib.reload` 热重载，失败回退旧模块）。
- **frontmatter 元数据**：`parameters`(JSON Schema) / `operation_targets`（操作→必有参数契约，支持 `*` 通配）/ `usage`（出错 JIT 注入）/ `risk`(read/write/exec/network) / `path_arg` / `url_arg` / `timeout` / `retry` / `op_semantics`(`idempotent|conditional|once`) / `stage`(plan/execute/both)。枚举非法 raise → bootstrap 跳过该技能。
- **注册中心查询 API**：`get_by_stage` / `get_by_risk` / `get_guard_meta` / `get_skill_list_str` 等。
- `get_loader()`（`progressive_loader.py:975-987`）全局单例且**自动 bootstrap**（修复 2026-11-11「无人调 bootstrap → 工具清单恒空」）。
- **热插拔**：`register_skill_executor` / `disable_skill`（下架同步进 guard 白名单与 prompt）/ `enable_skill`；⚠️ `register_skill_executor` 生产无调用点（只有测试用）。

### 2.2 execute() 管线（`progressive_loader.py:505-660`）

```
摘 _op_ctx → ToolGuard.begin（单检查点，拒绝即返回结构化 error_code + guard_deny JSONL）
→ 阶段八写操作意图日志 open_journal（EXECUTE / REPLAY / AMBIGUOUS_SIDE_EFFECT 三裁决）
→ 阶段五瞬态重试（attempts=1+meta.retry，只重试 EXEC_FAILED/未分类，线性退避，写类默认 0）
→ close_journal → _done（补 error_code + guard.finish + duration_ms 挂 metadata + run_log("tool_call")）
```

### 2.3 结构化 error_code 协议（13 个，`core/base_skill.py:13-27`）

`MISSING_PARAM` / `INVALID_TYPE` / `UNKNOWN_KEY`(一期仅告警) / `TRUNCATED_JSON` / `UNKNOWN_SKILL` / `PATH_ESCAPE` / `TIMEOUT` / `EXEC_FAILED` / `CONSECUTIVE_FAILURE` / `RISK_DENIED` / `AMBIGUOUS_SIDE_EFFECT` / `SYNTAX_ERROR`(.py 写前 ast.parse + ruff F821，坏内容不落盘) / `EXIT_NONZERO`(进程真跑了但测试没过=业务结果)。

**透传与回注链**：`SkillResult.error_code` → `execution_result["error_code"]` → `main_graph.last_error_code`（:1599）→ `planner._build_correction_hints`（`planner.py:1038-1131`，按 code 给修正策略 + 字符串兜底）→ 注入 `## 上一步执行失败` 段；`MISSING_PARAM` 时 JIT 注入全量 schema+调用须知。**坏计划前移拦截**：`params_invalid` 标记 → `build_plan_interception`（`main_graph.py:32-46`）不进执行直接 correction，省一次必败往返。

### 2.4 2026-12 未提交的 search 技能大改（+401 行）

从"LLM 假搜索"改为**真联网**：必应结果页抓取解析（`parse_bing_results`）+ 多路流水线（原 query ∥ 今日头条热榜 ∥ LLM 改写 ≤6 条补充查询 ∥ 新闻类加头条信息流，各路错峰 0.12s 防引擎降质）+ LLM 质量筛噪（4s 超时、宁滥勿缺）+ 确定性过滤百度百科词条；`engine` enum `[default, llm]`，LLM 只作显式兜底。⚠️ 附录 A 标注 `_search_toutiao` except 分支返回三元组疑似残留，会触发 AttributeError 静默降级整条 web 检索（**代码审读，未实测**）。

---

## 3. 权限与安全限制

### 3.1 入口与出口

- **input_guard**（`app/security/input_guard.py`）：长度上限 100000、危险命令黑名单（rm -rf/shutdown/reboot/mkfs）、危险关键词；接线在 `agent.py:92/167/250`（端点第一行，拒绝即 SSE `error`）。2026-11-10 已**移除 SQL 注入/XSS 正则穷举**（误杀 Markdown，入库参数化+前端转义）。
- **output_guard**（`app/security/output_guard.py`）：敏感信息正则掩码 + **`mask_server_paths`**（任务目录绝对前缀→相对 `tasks/`；剥 `/www/wwwroot/`、`/home/ubuntu/`、`/root/` 等服务器根），**只在前端可见出口调用，DB 与模型上下文保持原文**；接线覆盖 SSE step/complete/error、get-session 回放、非流式 execute（2026-11-25 用户安全反馈，TC-S8-09 10 例）。

### 3.2 沙箱与路径锚定

- **实际执行的是 restricted 模式**（`app/agent/skills/sandbox/skill.py`）：本机与生产**均无 Docker**——`subprocess.run(argv=[...])` 无 shell、stdin=DEVNULL、`-I` 隔离；file 模式 `-E -s` + `-c/runpy` 包装保证 `import app` 可用；超时默认 30s/上限 60s；stdout 8000/stderr 4000 截断；`PIP_CACHE_DIR`/`XDG_CACHE_HOME` 外置到系统临时目录 + `PYTEST_ADDOPTS=-p no:cacheprovider`（任务目录禁出 `.cache`）。
  - ⚠️ `app/security/sandbox/docker_sandbox.py`（DockerSandbox）当时**全仓零引用**，是未接线的备用实现——2026-12-19 已删除。
- **路径锚定**：`file_operations._is_safe_path/_is_safe_read_path`（`resolve().is_relative_to(tasks_dir)`，异常一律 False），覆盖 create/write/read/delete/move 全部调用点；`get_tasks_dir()` 优先级 `TASKS_DIR` env > `LOCAL_STORAGE_PATH` > `{仓库根}/tasks`；`_ensure_task_path` 强制覆盖 LLM 编造的 task_path，`_norm_rel` 剥 `./`/`tasks/`/任务目录前缀防嵌套写盘。
- **ToolGuard 参数级约束**：路径含 `..` 或系统敏感绝对前缀（/etc,/usr,/bin,/System,/root…）→ `PATH_ESCAPE`；URL 非 http/https 拒绝。

### 3.3 白名单与审批

- **stage 白名单**（`filter_skills_by_policy`，`progressive_loader.py:868-894`）：`plan` → 只注入 `risk==read` 的技能（规划期 prompt 不见 write/exec/network）；`execute` → 全量。⚠️ **只在 prompt 注入层过滤，ToolGuard 本身不校验 stage**——模型理论上仍可提名规划期技能（代码审读结论，见 §11）。
- **`tool_deny_risks`**：逗号分隔风险级黑名单，默认空不过滤。
- **风险门与 HITL**：`tool_approval_mode`（`auto`|`deny`，默认 auto）——`deny` 时 ToolGuard 第 5 关拒 risk∈{write,exec,network} → `RISK_DENIED`。但**交互式审批（HITL）尚未落地**：`supervisor_graph.py:280 should_human_confirm` **无调用点（未接线）**；`human_input_requested`/`danger_approval_*` 事件全仓 grep **0 命中**——实现在姊妹仓 AutoGen 后端（`agents/hitl.py`），本仓只有计划文档提及，要落地需 HITL 桥（计划文档 §0 明写）。
- **管理员角色**：`deps.get_current_admin_user` → 403 `INSUFFICIENT_PERMISSIONS`；**使用点仅 `users.py` 3 个接口**（用户列表/改用户/删用户）。
- **用户级 API key**：`users.deepseek_api_key`，每 turn 按 session→user 装入 `ContextVar`（asyncio task 隔离并发不串），失败回落系统 key；`GET/PUT /users/profile/llm-key` 掩码返回、先验证后存（DeepSeek `GET /models` 验证）。
- **端点鉴权**（未提交，TC-S16-21）：get-session/get-files/delete/status 匿名 401、非本人 404、admin 200；read-file/download 匿名 401。

### 3.4 守卫节点的半接线（注意区分两个 "guard"）

- `nodes/guard.py` 的 `Guard`：`check_input` **在用**（`main_graph.py:2734-2742` `_safety_check`）；`check_output`/`check_skill` 当时**生产无调用点**（只有单测）——2026-12-19 已删除。
- `skills/guard.py` 的 `ToolGuard`：才是工具执行闸（挂 `progressive_loader.py:526`）。两者同名不同物，文档里别混。

---

## 4. Agent 编排

### 4.1 主循环（`main_graph.py` 2957 行，命令式而非声明式 DAG）

```
execute() 791-1225（= 一个 turn）
 ├ 0. 任务注册/取消句柄/用量 scope/JSONL run 日志/用户 key 装载（814-870）
 ├ 2. ContextManager 初始化 + 会话 KV 续读（880-928，失败降级）
 ├ 3. 取消检查 → _safety_check → _detect_intent（932-941）
 ├ 4-5. 断点恢复 load_state + cap_restore；新任务 create_quick_todos；空清单降级默认待办
 ├ 6.0 direct_answer 快路径（1006-1033，未提交）：单条 [CHAT] 待办 + 未点名文件 → 一次 LLM 直答
 ├ 6. _execute_unified（1260-1533）逐 todo → _execute_todo_with_loop（1534-2421）
 │     while 未完成: hook1 → plan_action_with_feedback(思考+规划合并, :1787) → thought/planning 事件
 │                   → 坏计划拦截 / deliverable=answer 拦写文件 → next_moves → 执行（:2529 超时包装）
 │                   → _fast_observe 快路径 或 LLM observe 兜底 → observation/project_tree 事件
 │                   → 每 action 后 save_state 断点
 ├ 7-10. 待办失败判未完成（1039-1044）→ Supervisor 终检 evaluate（1047，reject 先落库再 error）
 │        → _integrate_results + generate_completion_summary（1061-1094）
 │        → 带缺口交付降级（1101-1110）或失败收尾（先落库再 error）
 └ finally: on_turn_end（全量压缩唯一入口）+ context_usage 事件 + KV 回写
```

- **step/turn 两级**承载所有横切能力（上下文钩子、计费、轮次预算、断点）。
- **对外只经 `on_step(step_type, data)` 回调**，节点内禁止构造 SSE 字符串（边界规则 R10）——编排与呈现解耦。

### 4.2 六节点与三个辅助图的生死（✅ 已复核 grep）

| 组件 | 生产路径？ | 证据 |
|---|---|---|
| `nodes/intent_detector`（LLM 意图 + 关键词兜底，新增 `deliverable` 字段） | ✅ 在用 | `main_graph:2746` |
| `nodes/planner`（quick_todos / direct_answer / **plan_action_with_feedback** / correction_hints） | ✅ 在用 | `main_graph:983/1022/1787` |
| `nodes/integrator`（整合 + 完成总结） | ✅ 在用 | `main_graph:843/1067/2784` |
| `nodes/guard` 的 `check_input` | ✅ 在用 | `main_graph:2736` |
| `supervisor_graph.SupervisorGraph.evaluate`（最终质量裁决，reject 即失败） | ✅ 在用 | `main_graph:470/1047` |
| `nodes/replanner`（渐进式重规划） | ❌ **死代码**，2026-12-19 已删 | 仅 `main_graph:18/471` import+实例化，全仓无调用点（✅ 复核）——"失败→replanner"实际由 `plan_action_with_feedback` 的 feedback 修正段承担 |
| `nodes/executor` | ❌ **死代码**，2026-12-19 已删 | 仅 `main_graph:456` 实例化，实际执行走 `get_loader().execute`（✅ 复核） |
| `graphs/safety_graph` | ❌ **死代码**，2026-12-19 已删 | 全仓零引用（✅ 复核） |
| `graphs/dynamic_subgraph` | ❌ 未用，2026-12-19 已删 | `main_graph:459` 实例化后从未调用，仅 1 个单测 |
| `Planner.plan_action` / `_plan` / `_is_task_complete` | ❌ 死代码，2026-12-19 已删 | 无调用点 |

### 4.3 三个"降本增效"快路径（2026-12 未提交）

1. **think+plan 合并**：生产取证 45 次 LLM 调用里 think/plan 各 16 次 → 合并为单次 `plan_action_with_feedback`，thought 从输出 `思考:` 行回填（`planner.py:869-1010`，`main_graph:1787`）；失败降级路径不变。
2. **observe 确定性快路径** `_fast_observe`（`main_graph:301`，消费 `:2055-2072`）：写类动作成功 + 输出 ≤`observe_fast_max_chars`(2000) + 有产出声明 → 磁盘判定直填观察，省一次 LLM observe；读类/超长/无声明/判不了一律回 LLM 兜底；`skipped` 分支确定性判 completed=true，切断"跳过→判未完成→再读"死循环。
3. **direct_answer**：`QUICK_TODOS_PROMPT` 打 `[CHAT]` 标记 → 单条 chat 待办且任务未点名文件 → 一次 LLM 直答不进循环；失败降级统一引擎（`planner.py:668`、`main_graph:1006-1033`）。

### 4.4 SSE 事件协议（`endpoints/agent.py`，1266 行）——**17 种**

- 框架级 5：`start` / `heartbeat`(30s) / `stopped` / `error` / `complete`；
- on_step 透传 12：`planning` `resumed` `todos` `todo_start` `todo_complete` `thought` `next_moves` `observation` `project_tree` `final_summary` `context_usage` `checkpoint_error`（+ `error`/`complete` 双通道共用名 → 去重合计 17）。
- **先落库再推终态**（`agent.py:437-459`）：前端收 `complete` 立刻断开 → 后置 await 被 `CancelledError` 打断（2026-11-09/10/14 三次生产实测）；assistant 正文用**独立协程 + 独立 DB 会话** `_persist_assistant`。
- 断连/取消三连：`cancel_signal.cancel`（LLM 调用即刻感知）→ `task_manager.stop_task` → `asyncio.Task.cancel()` + `graph.cancel()`；心跳循环兜底（任务不在跑就推 `stopped` 断流）。

---

## 5. 异常降级（非关键路径降级 / 关键路径 fail-fast）

### 5.1 降级点清单（24 处，全部 try/except → log + 继续；详表见附录 C §1）

`main_graph.py` 内 14 处：ContextManager 初始化(:882) / hook1(:1768) / hook3(:1176) / 用量 scope(:848) / JSONL 打点(:857) / 用户 key 装载(:866) / 用量续读降级 0(:908) / **Planner 空待办→合成默认待办**(:997) / 断点保存失败忽略(:1160) / pending_action 快照只上报(:2696) / 直答失败降级统一执行(:1021) / 收尾文件树兜底(:2836) / 内容回注失败降级旧文案(:198) / 用量推送失败忽略(:1223)。

其他模块 10 处：LLM 打点永不阻塞(`factory.py:227-244`) / planner LLM 失败→启发式规划(`planner.py:559`) / plan_action_with_feedback 失败→`general_response` 降级(`:1014`) / observe LLM 失败→降级 dict(`:1494`) / judge_continue 失败默认 True(`roundcap_judge.py:27`) / execution_journal 全 DB **fail-open**(`:410`) / task_persistence fail-open(`:53`) / sweep_orphan_tasks 忽略(`db/session.py:199`) / 历史块读取失败 msgs=[](`agent.py:72`) / on_session_start 归入 ContextManager 同一 try。

### 5.2 关键路径 fail-fast（必须拦）

输入安全检查不过即终止（`main_graph:934/2734`）；ToolGuard 六类结构化拒绝不进 skill；认证/授权 401/403 直接抛；预算耗尽 `check_budget` 直接 raise（`factory.py:176-179`）；**禁止假完成**——待办失败/错误残留发 `error` 不发 `complete`（`main_graph:1038-1130`，轮次截断除外）。

### 5.3 断点、幂等与恢复

- **写操作幂等** `execution_journal.py`：执行前写 intent(running) → 后回写 done/failed；裁决树 `EXECUTE / REPLAY / AMBIGUOUS_SIDE_EFFECT`；语义五级解析 `op_semantics[*]` → `retry>=1` → `risk=read` → **兜底 once（不可重放）**；`done` 120s 新鲜窗内重放、过期放行；已判 ambiguous 后模型原样重发=知情决定放行（防一次性操作永久卡死）；DB 全 fail-open。
- **PostgresSaver checkpoint**：断点存 `working_memory` 表（key=`execution_state`），序列化 scratchpad/todos/iteration/errors/failed_error/pending_action/version。
- **version 乐观锁**：`save_working(expected_version=…)` CAS，冲突采纳库内新基线重试一次，仍失败 → SSE `checkpoint_error`（每轮最多 3 条）。
- **pending_action 写前快照**：派发前落库（只存 action + params sha256 前 8 位），进程被杀时库里留"卡在哪一步"；恢复写「【断点】上次中断时正在执行: X」。
- **失败断点续跑**：失败收尾 `note_failure` 不抹待办 → 下一轮 `judge_continue`（一次轻量 LLM，失败默认继续）→ 继续则 `extend_budget`+`prepare_resume`（FAILED/IN_PROGRESS 复位 PENDING），新任务则丢断点。
- **task_persistence**：终态同步 UPDATE tasks（fire-and-forget、completed 不被覆盖、fail-open）；启动 `sweep_orphan_tasks()` 把超 2 小时 running/pending 置 failed。
- **取消**：`CancelSignalManager` 单例 + `cancellable_chat`（LLM 调用期可中断）+ 每次 LLM 调用后 `_check_cancelled()`。

---

## 6. 错误熔断（三层 + 防失控）

### 6.1 三层熔断

| 层 | 机制 | 位置 |
|---|---|---|
| 调用级 | 同 `call_key`(action+排序 params) ≥3 → `exit_reason="duplicate_call"` 中断本待办循环 | `main_graph:1934-1944`、上限 `:1601-1604` |
| 工具级 | 连续失败 ≥ `tool_consecutive_fail_limit`(默认 2) → 拒下一次 `CONSECUTIVE_FAILURE` | `skills/guard.py:223-245` |
| LLM/Provider 级 | **无 429/5xx 自动重试、无 fallback 模型**；唯一硬熔断是预算四态机 | 见 6.2 |

**工具级熔断的 2026-12-09 新契约（分桶 + 半开冷却）**——生产复盘 session_1795066602864：sandbox 两次"假失败"（参数形态错 + `exit_1` 测试没过）攒满阈值 → 正确形状的 pytest 被连拒 2 轮，用户被迫 4 次"重新执行"；且计数是进程单例、`reset()` 无生产调用路径 → 拒绝窗焊死到进程重启。修法：
1. **分桶豁免**：`tool_fail_exempt_codes`（默认 `AMBIGUOUS_SIDE_EFFECT,MISSING_PARAM,INVALID_TYPE,PATH_ESCAPE,EXIT_NONZERO`）+ detail 文案兜底（`exit_` 前缀 / 含"文件不存在"、"任务目录外的脚本"）**不进熔断计数**——业务结果与参数形态错 ≠ 工具故障；
2. **半开冷却**：达阈值开拒绝窗 `tool_consecutive_fail_cooldown`（默认 120s），冷却到期放行**一次探测**：探测失败刷新窗口、成功清零——工具不再焊死；`cooldown<=0` = 旧行为永久熔断；
3. sandbox 非零退出统一打 `EXIT_NONZERO`，planner 给专属修正策略（读输出改代码后重跑、禁换工具禁调参重试）。
契约测试：`tests/test_agent/test_breaker_half_open.py`（8 例，TC-S16-15）。

### 6.2 LLM 层现状（如实）

- **无 HTTP 级重试/降级模型**（`grep retry|fallback|429` 在 `router.py`/`providers/*` 零机制命中）；超时默认 120s；有 task_id 走 `cancellable_chat`。
- **预算拦截是唯一硬熔断**：`budget_manager.py` 日/月限额（env `BUDGET_DAILY_LIMIT=10.0`/`BUDGET_MONTHLY_LIMIT=100.0`），四态 NORMAL/WARNING(80%)/DEGRADED(95%)/EXHAUSTED(100%)，超额直接 raise。
- "重试"实际由**外层执行循环**承担：correction 带 `last_error` 重规划、下一轮必须引用错误并重试原动作（有测试钉死）。
- 用户 key 失败回落系统 key；planner/observe/judge 的 LLM 异常全部降级。

### 6.3 防失控

- **30 轮硬上限**：`AGENT_MAX_ROUNDS=30`（`execution_state.py:119`）；第 26 轮起 `_budget_hint` 注入收敛指令（`main_graph:526`）；达上限 `_rounds_capped` → `cap_notice` 追加"请输入:继续执行" → `cap_restore` 判续/弃。
- **末轮强制交付**（`main_graph:1712-1726`）：最后一轮禁止再收集信息、必须产出交付物（针对"生产 5 轮全在读文件"事故）；`deliverable=answer` 时变体"直接作答、禁止写文件"。
- **轮次预算动态追加**（默认 5 轮，上限 16）：缺件清单缩短 +2、**测试失败数下降 +2**（`_extract_fail_count` 纯函数解析 pytest/unittest，混合输出返回 None 不给 0，防给倒退轮次续命）、成功落盘新文件 +2、另有 +1 退款机制。
- **咨询类禁写文件**：`deliverable=answer` 时写文件族计划拦截走"天然跳过"，第 3 次强制 `file_blocked` 收尾——循环必有出口。
- **LoopDetector：文档有、代码没有** ✅（当时状态；2026-12-19 Task 4 已接线 `detect()`，metrics 注释已同步改"与运行时同源"）：`grep -rn 'loop_detector' app` 只有 `main_graph:24`(import) 与 `:472`(持有实例)，**无 `detect()` 调用点**；`state.py:142` 的三类检测（精确循环≥3 / 振荡 / 无进展）与 `fallback_action` 是死持有，`app/eval/metrics.py:8` 还在"离线复刻运行时 LoopDetector 语义"——复刻的是一个没跑的检测器。

---

## 7. 观测与评审

### 7.1 四轨可观测

| 轨 | 内容 | 关键位置 |
|---|---|---|
| loguru 文本日志 | `[{request_id}]` 贯穿（contextvar patcher）、`[LLM] model/provider/latency_ms/prompt_tokens/completion_tokens/cost` 全仓唯一打点处、10MB 轮转/30 天保留 | `utils/logger.py:32-80`、`llm/factory.py:225-244` |
| `execution_nodes` 落库 | 逐步持久化；`meta_data` 三元组 `duration_ms/error_code/request_id`（唯一写入 `_save_execution_node`，三元组装载点 `main_graph:2030-2052`）；回放接口补字段 | `main_graph:641-749`、`agent.py:789-802` |
| JSONL run 日志 | `logs/runs/{session_id}_{ts}.jsonl`，一 turn 一文件；事件 `llm_call` / `tool_call` / `guard_deny`；**params 只存键名+大小摘要**（防日志爆炸）；每条带 ts/event/request_id；写失败仅 warning | `app/agent/trace.py`（:70-81 摘要策略） |
| SSE `context_usage` | used(真实峰值)/ratio/compress_count/billed_*/step/used_est，step 级 + turn 收尾两处推 | `main_graph:1768-1777`、`:1200-1222` |

**三角定位法**（`trace.py:3-6` 设计意图）：一次失败调用从 DB(执行步骤+三元组) × JSONL(事件流) × app.log(`[LLM]`+request_id) 交叉确认。

### 7.2 评审机制

- **`roundcap_judge.py`**：`judge_continue(task, prior)` 一次轻量 LLM（cost 策略、temperature 0.1、max_tokens 80）判"继续/新任务"，解析失败默认继续；`cap_restore` 只在截断或失败收尾时惊动 judge，普通恢复（如取消）不惊动；失败但待办全完成=无可续断点直接丢。
- **`SupervisorGraph.evaluate`** 终检：reject 即任务失败（先落库再 error）。
- **`nodes/guard.Guard.check_input`** 入口安全（check_output/check_skill 未接线，2026-12-19 已删）。
- **integrator 完成总结硬规则**（`integrator.py:16-53`）：「未完成/受限」只准来自非 ✅ 待办或明确降级；**节选截断、缺验证数据不算未完成**；全 ✅ 省略本节、不编造；`_todo_status_line` 按 todo_id 对齐（禁止位置 zip 错位，2026-11-25 生产事故）；summary 截断 100→600 字。
- **主闸"未完成"判定**：承诺文件全在磁盘=已完成；工具成功但观察判未完成 ≠ 工具失败（进入重试）；提到的文件没生成=未完成禁打勾。

### 7.3 双门禁（并列、互不替代）

| 门禁 | 定位 | 机制 |
|---|---|---|
| `run_golden.py` | **函数级回归门禁** | 全量 `pytest tests/ -q`；`--fast` 跳过真实 LLM 用例；新增失败 exit 1；豁免唯一入口 `tests/golden_allowlist.txt`（**当前为空=全量必须全绿**），清单只能变短 |
| `run_eval.py` + `evals/` | **任务级质量门禁（LLM-as-judge）** | 客观指标硬阈值（`thresholds.default.yaml`：max_prompt_tokens 60000 / max_llm_calls 40 / max_cost 0.5 / max_step_actions 30 / max_tool_failure_rate 0.15 / require_completed…）+ 5 维 rubric（plan_quality / step_efficiency / tool_selection / result_completeness / error_recovery，1-5 分，均分 ≥3.0 且无 high issue）→ `merge` 出 `pass/fail/pass_unverified` + `optimizable` 建议；judge temperature=0 + trace 哈希缓存 + `PROMPT_VERSION` 失效；退出码 0/1/2 |

- 测试铁律（`tests/GOLDEN.md`）：**新问题先补用例再修（先红后绿）、每次改动跑全量、豁免必写原因、清单只能变短、隔离比跳过安全**。
- `TESTCASES.md` 是人话版场景目录（17 场景、130 条 TC，✅自动/🟡手动/⏸隔离/✍待补），复杂修复把生产现场证据（时间、session_id、根因、修法）写进用例行——本仓库惯例。

---

## 8. RAG 与记忆（现状要如实说）

### 8.1 四套"检索/记忆"能力的真实状态

| 子系统 | 一句话现状 | 生产接线 |
|---|---|---|
| `experience/` 经验库 | 全内存实现；"向量检索"实为 **LLM 逐条打分**（docstring 自述"伪嵌入"），关键词路是词重叠率（自述 BM25 简化）；`experiences` 表**无 embedding 列** | ❌ **未接线**（当时）：`planner.py:1678-1685` import 被注释、`return None`；Saver/Reranker 无调用方、无测试 —— **2026-12-19 B3-P0 已接线**（`_retrieve_similar_experiences` → PgExperienceStore PG 子串/关键词 ILIKE 检索，零 LLM） |
| `memory/` 三层 | 4 张 PG 表 + 内存镜像；真正用到的只有 `conversation_messages`（写+读）与 `working_memory`（断点） | ⚠️ 半接线：`initialize()/load_from_db()/save_all_to_db()/get_context_for_llm/save_episode/remember_fact/recall_fact/search_memory` **全库无调用方** → semantic_facts/episodic_events 无写入方也无读取方 |
| `context/recall.py` 分层召回 | trigger 快层 → 向量阈值层（内存余弦）→ LLM 层**只有占位未实现** | ✅ 随 ContextManager 每 turn 生效，但 `trigger_map` 生产默认空 → **实际只有向量层在跑**；向量索引是实例内存 → **只在单 turn 内跨 step 生效，不跨 turn** |
| 独立知识库 / 文档 RAG 问答 | **不存在** | — |

**"检索"全家福** = `search`（联网，见 §2.4）+ `search_files`（任务目录正则/glob，无索引）+ `experience`（2026-12-19 已接线）+ `context recall`（会话内）。`ItemType.KNOWLEDGE` 只是枚举。

### 8.2 pgvector / 二期

- `pyproject.toml:53-54` 声明 `pgvector>=0.2.0`，**全库无 `Vector(` / 无向量列 / 无 pgvector 迁移**；`models/experience.py:47` docstring 曾写"向量相似度检索 (pgvector)"（规划描述，与实现不符）——2026-12-19 已改为现状描述（当前 ILIKE 关键词检索，向量二期）。
- README_CONTEXT §7 的说法属实：跨会话知识库缺 embedding 列（二期迁移）。

### 8.3 真正回注进 LLM prompt 的记忆只有两条

1. **history_note**：`conversation_messages` 最近 6 条（去重本轮任务、每条截 300 字）→ `state.context["history_note"]` → 并入 thought_context 与 direct_answer；
2. **断点状态**：`ExecutionStateManager` 的 todos/scratchpad/pending_action（scratchpad 恢复后**不进 prompt**，只给 cap_restore judge 与记录用 → 恢复轮 LLM 只看到 todos + history_note）。

（`PgSaverStore` 想承接上下文卸载原文，但全库无实例化/注册，且 `put(value=)` 与 `PostgresSaver.save_working(memory_value=)` 形参不匹配、`get_working_sync` 不存在 → 当时**跑不通**，静态判定——2026-12-19 Task 11 已删除该类，外部存储仅 memory。）

---

## 9. 故障排查（手册素材）

### 9.1 一次失败怎么查（三角定位）

```bash
cd AiAgent_backend_langgraph
ls -t logs/runs | head                                  # 最近 turn 的 JSONL
grep '"ok": false' logs/runs/<session>_<ts>.jsonl        # 哪次 tool_call 失败、error_code/duration
grep '"event": "llm_call"' logs/runs/<file> | tail -20   # model/latency/tokens/cost
grep '\[LLM\]' ../logs/app.log | tail -50                # loguru 侧同一批打点（带 request_id）
grep '\[checkpoint_error\]' ../logs/app.log              # 断点写库失败
# DB 侧：execution_nodes（meta_data 三元组）、tasks、action_journal、session_contexts[context_usage]
```

**app.log 落点（2026-12-19 实测确认，C5）**：

- 配置 `app/core/config.py:154-156` 默认 `../logs/app.log`（.env:6 同值）；**锚定 backend 目录**（`app/utils/logger.py` `_resolve_log_path`，2026-12-19 起不随启动 CWD 漂移）：
  - 本地（仓库根 `程序/AiAgent/AiAgent_backend_langgraph`）：`程序/AiAgent/logs/app.log`（即仓库根上一级 `logs/`）；
  - 生产（`cd /www/wwwroot/aiagent/AiAgent_backend_langgraph` 起服）：`/www/wwwroot/aiagent/logs/app.log`；
  - `.env` 里 `LOG_FILE_PATH` 设绝对路径可覆盖落点。
- 历史坑（已修，回归 `tests/test_utils/test_logger.py` 4 例）：①旧代码相对路径按启动 CWD 解析，cwd 一变落点就漂（实测从 /tmp 启动落到 /private/tmp/logs/）；②`logger.py` 末尾 `logger.configure(handlers=[])` 把刚加的 sink 全清掉 → app.log 长期 0 字节（三角定位"日志"一角失效，实测该文件自 9/24 创建起 0 字节）。
- ⚠️ docker 部署（`docker/docker-compose.yml:36` 卷 `../logs:/app/logs`）：按上述锚定落点为容器内 `/logs/app.log`，**不在挂载卷内**，容器重建即丢——docker 场景建议 .env 设 `LOG_FILE_PATH=/app/logs/app.log`。

### 9.2 错误码体系（`docs/reference/error-codes.md`，173 行）

- §1 响应信封 `{error, status_code, error_code, extra}`；422 带 `details[]`；500 生产脱敏；
- §2 **HTTP 侧 5 类 16 个**（认证 4 / 权限 4 / 资源 4 / 请求 2 / 服务 2）；
- §3-4 deps 层 401/403（裸 `HTTPException` 20 处 **2026-11-17 已清零**，新代码禁止引入）；
- §5 Agent SSE 流错误 ↔ 落库状态表（complete/error/stopped → completed/failed）；
- §6 新增错误码检查单（5 步：TOOL_ERROR_CODES + 表 + correction 分支 + 测试断言）；
- §7 **工具层 13 个**（与 §2 并行不交叉，管循环内 correction 不走 HTTP）。

### 9.3 工具与脚本

| 入口 | 用途 |
|---|---|
| `bash scripts/code_audit.sh` | 巡检（ruff F821 / vulture 不可达 / F401-F841 / pylint 重复 / TODO 计数），P0>0 退 1；cron 每周一 09:00 |
| `.venv/bin/python run_golden.py [--fast]` | 回归门禁 |
| `.venv/bin/python run_eval.py --cases evals/cases/smoke.yaml [--no-judge\|--require-judge]` | 任务级评测（`--session-id` 单条调试、`--mode run` 主动跑新任务） |
| `scripts/smoke/`（12 个脚本 + SMOKE.md） | 真实链路冒烟：dbg_flask / smoke_anchor / rmdir / prod_batch / move_e2e / lg_stream / smoke_pathfix / fullstack_flask / fastapi_batch / four_errors / resume / triple_fix（SMOKE.md 表只列 8 个，4 个未进表） |
| `scripts/migrate.sh` | Alembic 迁移封装 |

跑法：本地起 `uvicorn app.main:app --port 8000` → `.venv/bin/python scripts/smoke/<脚本>.py`，判据=末行 PASS/FAIL。

### 9.4 任务目录 `tasks/`

- 根：`TASKS_DIR` env > `LOCAL_STORAGE_PATH` > `{仓库根}/tasks`；命名 `auto_project_<unix_ts>`（**当前实测 435 个目录**，含大量测试/冒烟产物）；
- 内容=任务产出的临时代码；**禁生成 `.github/.cache`**（sandbox 缓存外置 + 提示层引导，commit `0c8ad86`）；
- 生命周期：创建锚定 → 回写三件套（context_obj.task_path + 内存 + DB `SessionContext`）→ 读取展示（`_build_task_tree`，dotfile 可见、.git/.venv 隐藏）→ **会话删除级联清理**（子表 `information_schema` 动态发现 + 磁盘目录路径校验/共享目录跳过，生产曾清 2754 行 + 31 目录）。

---

## 10. 持续迭代计划

### 10.1 进行中（工作区未提交，23 改 + 11 新文件，需走门禁后提交）

| 项 | 内容 | 证据 |
|---|---|---|
| 熔断分桶 + 半开冷却 | 见 §6.1，P0，8 例新测试 | TC-S16-15（`golden --fast` 434） |
| think+plan 合并 | 见 §4.3 | TC-S16-16（439/440） |
| observe 快路径 + 读跳过回注 | 见 §4.3，生产取证 46/57 步是 LLM 调用 | TC-S16-17/18（448/451） |
| 邮箱验证码闭环 | `email_verifications` 表 + 发码/限频/状态机/防枚举/dev 回显，17 单测 + 本地冒烟 19/19 | TC-S16-20；迁移 `011_add_email_verifications`（**注意：库表实际由 create_all 管理，alembic_version 全空**） |
| 端点鉴权守卫 | get-session/get-files/delete/status 匿名 401、非本人 404、admin 200 | TC-S16-21，6 例 |
| auth 域切 LangGraph | mapUrl `isAuth` 分流 `/api/auth/*`→`/lg-api`、用户迁移、SECRET_KEY 轮换 | TC-S16-22（生产已实测通过） |
| direct_answer / intent `deliverable` | 见 §4.3 | test_direct_answer.py |
| search 真联网改造 | 见 §2.4 | 未见测试文件（**待补用例**） |

### 10.2 已排期待办（`docs/plans/current-sprint.md` 待办清单）

- [ ] `app/api/v1/router.py` 死代码清理（或恢复为唯一挂载方式，二选一收口）；
- [ ] AutoGen 后端（:8001）ContextManager 二期评估（引用的 `CONTEXT_MANAGER_PLAN.md §8` **文件不存在**，需先补文档）；
- [ ] 会话删除级联未覆盖：`session.py::DELETE /{session_id}` 旧接口（前端不用）未接；**未做"启动扫孤儿目录"兜底**（历史遗留 42 个非本用户目录未动）；
- [ ] 镜像构建复核：Dockerfile 已改 `pip install .`，本机无 docker，待有 docker 的环境跑 `docker compose build`。

### 10.3 二期/规划项（文档明示）

| 项 | 出处 |
|---|---|
| 跨会话知识库 pgvector 迁移（experience 加 embedding 列） | README_CONTEXT §7、code-map §七 |
| ContextManager embedding 同步 httpx → async | 同上 |
| `calibrate()` 接 API 真实 prompt_tokens 校准闭环 | 同上 |
| AutoGen 后端接入 ContextManager（包装 `OpenAIChatCompletionClient.create()`） | README_CONTEXT §7 |
| 交互式审批 HITL 桥（`tool_approval_mode` 已留钩） | tool-harness-upgrade §0 |
| OTel / Langfuse 二选一评估（依赖已删，Trace 稳定后再议） | tool-harness-upgrade 阶段七 |
| experience 经验库真正接入 planner（`planner.py:1680 TODO`） | 代码 TODO |

---

## 11. 不足与改进（方案规划）

> 每条：现状（证据）→ 影响 → 建议方案（分层给"改什么 + 示例"）。

### A. 代码与文档不一致（先修文档，成本最低）

| # | 现状（证据） | 影响 | 建议 |
|---|---|---|---|
| A1 | **LoopDetector 未接线**（`grep loop_detector` 仅 import+持有，✅ 复核），但 overview/interview/边界文档都写"三类死循环检测在跑" | 讲出去的卖点是假的；评测还在"离线复刻"一个没跑的检测器 | 二选一：① 在 `_execute_todo_with_loop` 接 `detect()`（检测到 → `fallback_action` + 终止）并补测试；② 从文档删除该描述、删死代码。**建议 ①**——防失控层现在实际只有 30 轮上限 + 重复调用 3 连 + 末轮强制交付三件 **（✅ 已修 2026-12-19 走①：state.py 两判据 bug 修正 + main_graph 五处接线，test_loop_detector 6 例，TC-S16-25）** |
| A2 | SSE 事件 **17 种** vs `api-spec.yaml`/overview 写 16（漏 `checkpoint_error`） | 前端/联调按文档会漏订阅 | 改文档 1 处 + 在 api-spec 补 `checkpoint_error` 定义（✅ 已修 2026-12-19：api-spec.yaml/overview.md/error-codes.md 对齐 17 种，逐发点字段清单见 docs/reference/sse-events.md） |
| A3 | overview 写"9 个迁移"实际 11 个；`CLAUDE.md`、`CONTEXT_MANAGER_PLAN.md` 被引用但不存在；GOLDEN/interview 写"15 场景 68 用例"实际 17 场景 130 条 TC | 讨论/交接时引用失效 | 文档巡检一次：数字类全部按 `ls alembic/versions`、`grep -o 'TC-S..' \| sort -u \| wc -l` 重写；补两个缺失 md 或删引用 **（✅ 已修 2026-12-19：11 处勘误（11 迁移/17 场景 130 TC/失效引用删除），T10 主 agent 亲做，TC-S16-31）** |
| A4 | `models/experience.py:47` docstring 写 "pgvector 向量检索"（实现是 LLM 打分） | 误导接手人 | 改 docstring 为"当前 LLM 打分，pgvector 二期" **（✅ 已修 2026-12-19：按 2026-12-19 真实现状改写为 ILIKE 关键词检索零 LLM（T15 接线后形态，非原拟 LLM 打分），T8，TC-S16-31）** |

### B. 架构性不足（要排期）

| # | 现状 | 影响 | 建议方案 |
|---|---|---|---|
| B1 | **LLM 层无 429/5xx 重试、无 fallback 模型**（grep 零命中） | Provider 抖动直接变成任务失败或烧轮次 correction | 分层方案：**层1 单请求**（tenacity 已在依赖里，对 429/5xx/超时做 1-2 次指数退避，幂等安全）→ **层2 选型**（router 同 strategy 内备选模型降级，如 deepseek→kimi）→ **层3 执行层**（现有 correction 兜底不动）。先只做层1，风险最小 **（✅ 已修 2026-12-19：层1 已修：手写两段退避 _RETRY_DELAYS=(1.0,2.0) 未引 tenacity，test_transient_retry 17 例；层2 fallback 模型/层3 未做留二期，TC-S16-24）** |
| B2 | **stage 白名单只在 prompt 注入层，ToolGuard 不校验 stage**（代码审读） | 模型理论上可在规划期提名 write/exec 技能，白名单只是"提示不是约束" | `ToolGuard.begin` 加第 0.5 关：按当前 stage 校验 `get_guard_meta(name).stage` → 不符回 `RISK_DENIED`/新 code；先在测试开启观察误伤 **（✅ 已修 2026-12-19：已修：begin() 加 stage 参数 + 1.5 关卡回 STAGE_DENIED（语义比 RISK_DENIED 更准），test_guard_stage 8 例，TC-S16-26）** |
| B3 | **RAG 薄弱**：experience 死代码、memory semantic/episodic 只写不读、无知识库、recall LLM 层未实现、trigger_map 生产为空、向量索引不跨 turn | 跨会话"越用越聪明"目前是空的；重复任务每次都从零 | 分三期：**P0 接线**（planner `_retrieve_similar_experiences` 恢复调用 + 给 MemoryExperienceStore 换成 PG 子串/向量检索，先让经验库有读写）→ **P1 pgvector**（`experiences.embedding` 列 + 迁移，检索改余弦，替换"每条一次 LLM 打分"的高成本路径）→ **P2 跨轮持久**（ContextManager 向量索引落 session_contexts 或向量表，turn 结束不丢） **（✅ 已修 2026-12-19：P0 已修：恢复调用 + PgExperienceStore ILIKE 零 LLM + recorder 幂等落库，test_experience_wiring 11 例；P1 pgvector / P2 跨轮持久留二期，TC-S16-30）** |
| B4 | **死代码群**：Replanner / Executor / SafetyGraph / DynamicSubgraph / `Planner.plan_action` / `_plan` / `_is_task_complete` / `_execute_sequential_with_retry` 系（阶段五已删 421 行，这批是残留） | 误导阅读与评审（时序图里"失败→replanner"是假的）；vulture 巡检应能抓 | 一次独立 PR：grep 全仓引用归零 → 删除（历史可从 git 找回）→ `code_audit.sh` 加"死组件黑名单"断言 **（✅ 已修 2026-12-19：已修：删 7 文件 + patch 级删（含 _execute_sequential_with_retry 前阶段已删），grep 归零 + code_audit P0=0；'死组件黑名单断言'未加留后续，TC-S16-31）** |
| B5 | `PgSaverStore` API 不匹配（`value=` vs `memory_value=`、`get_working_sync` 不存在）且未注册 | 配置 `context_external_store=pgsaver` 会静默失效甚至报错（被 try/except 吞成降级） | 对齐 PostgresSaver 接口 + `register_store("pgsaver", …)` 接线 + 加一条集成测试；或删类、文档标"仅 memory" **（✅ 已修 2026-12-19：已修（走'删类'路线：零实例化+3 个 API 级错误既死又坏），配置/文档标'仅 memory'，TC-S16-31）** |
| B6 | **厚端点** `endpoints/agent.py` 1266 行（SSE 桥、会话落库、历史拼装、文件树、回放全在里面） | 改动风险集中、回归面大 | 按边界规则持续下沉：事件桥/落库/回放各拆 module，端点只留编排（boundaries.md 已有此约定） |
| B7 | `reranker.filter_by_threshold` 比较的是 `success_count >= threshold`（疑似语义 bug，静态判定） | 若接线会误过滤 | 若 B3-P0 接线，一并修 + 补测试 **（✅ 已修 2026-12-19：已修：与 _calculate_score 同口径比分数 + 增 query/context 可选参，test_experience_reranker 4 例先红后绿，TC-S16-27）** |

### C. 工程与运维小项

| # | 现状 | 建议 |
|---|---|---|
| C1 | `tasks/` 累积 435 个目录（含测试/冒烟产物），无启动孤儿扫描 | 加启动 `sweep_orphan_tasks_dirs()`（对齐 DB 侧清扫）：>N 天且无会话引用 → 移到 `tasks/_trash` 保留 7 天 **（✅ 已修 2026-12-19：已修：sweep_orphan_tasks_dirs() >7 天无引用移 tasks/_trash（只移不删），接线 init_db lazy import，test_session_cleanup 24 例，TC-S16-29）** |
| C2 | `docker_sandbox.py` 零引用；本机/生产都是 restricted 沙箱 | 文档明示"当前无 Docker 隔离，靠 argv 无 shell + 路径锚定"；或删文件 **（✅ 已修 2026-12-19：已修：删文件+目录，文档已明示 restricted 沙箱，TC-S16-31）** |
| C3 | 依赖漂移第二例：`langgraph/langchain/tenacity` 声明未用（第一例 OTel/Langfuse 已删） | `pyproject` 删除或真正接入；tenacity 若按 B1 引入则保留 **（✅ 已修 2026-12-19：已修：删 langgraph/langchain 系 4 项（tenacity 保留但 B1 最终手写未用它，9 个疑似死依赖候选留计划待用户决定二轮），TC-S16-31）** |
| C4 | `tests/test_auth` 等被 conftest 整文件 skip；全量墙钟 286s 且波动 20~150s | 补隔离测试库后恢复 skip 项；慢用例标 `LLM_TESTS` 走 `--fast` |
| C5 | ✅ 2026-12-19 已确认+修复：落点=锚定 backend 目录的 `<仓库根>/../logs/app.log`（本地 `程序/AiAgent/logs/app.log`，生产 `/www/wwwroot/aiagent/logs/app.log`）；原配置相对 CWD 会漂移，且 `logger.configure(handlers=[])` 清空 sink 致 app.log 长期 0 字节 | 已写进排障手册 §9.1；logger.py 两处已修，回归 `tests/test_utils/test_logger.py` |
| C6 | search 技能 +401 行未提交且**无测试**（违反"先补用例再修"） | 补 `test_search.py`（解析/去重/兜底分支）+ smoke 后再提交 **（✅ 已修 2026-12-19：已修：test_search.py 10 例补齐（T2），TC-S16-23）** |
| C7 | `_search_toutiao` except 返回三元组疑似残留（会静默降级整条 web 检索，**未实测**） | 跑一次带异常注入的单测确认；修返回形状与日志文案 **（✅ 已修 2026-12-19：已修：except 统一返回 []，test_search 10 例，TC-S16-23）** |

### D. 方法论（已验证有效、建议保持）

- **生产现场驱动修复**：每条修复都带 session_id + 时间 + 根因 + 修法进 `TESTCASES.md`（TC-S16 系列就是这么长出来的）；
- **先补用例再修（先红后绿）+ 每次改动跑全量 + 豁免清单只能变短**；
- **非关键路径降级、关键路径 fail-fast**；**先落库再推终态**；
- **双门禁并列**：函数级 golden 管回归、任务级 eval 管质量，case 用 `source:` 回链用例编号。

---

## 附录索引（合并版已含全文，见本文后半部分）

| 附录 | 覆盖 |
|---|---|
| 附录 A | 工具调用与权限：技能体系/渐进加载/ToolGuard 五关卡/error_code 全集/权限与沙箱/stage 白名单/search 大改 |
| 附录 B | 观测与评审：四轨可观测/评审机制/双门禁/计费口径/HITL 事件归属 |
| 附录 C | 异常降级与熔断：24 处降级点/fail-fast/三层熔断/防失控/断点幂等/未提交 main_graph 12 项改动 |
| 附录 D | RAG 与记忆：experience/memory/context recall 全量核查、接线生死表、断点回注链路 |
| 附录 E | 编排与排查：execute 函数地图/节点生死表/SSE 协议/排查命令/任务目录生命周期 |

---

# 附录 A：RiffCode 工具调用与权限限制 —— 代码级实现笔记

> 范围：`app/agent/skills/`（技能/ToolGuard/沙箱）、`app/security/`、`app/core/config.py` 工具层配置、
> `app/api/deps.py` 管理员权限、用户级 API key、search 技能 2026-12 未提交大改。
> 每条结论带 `文件:行号`；推断/未实测项标注『未验证』或『代码审读』。

## 1. 技能/工具体系 `app/agent/skills/`

### 1.1 目录结构
- 9 个技能目录（各含 `SKILL.md` + `skill.py`）：`code_generator`、`core`（基类+加载器）、`data_processor`、
  `file_operations`、`general_response`、`http_client`、`notification`、`sandbox`、`search`、`search_files`；
  另有 `guard.py`（ToolGuard）。证据：`find app/agent/skills -name SKILL.md` → 9 个。
- `skills/__init__.py:8-14` 导出 `BaseSkill/SkillResult/ProgressiveSkillLoader/SkillMetadata/get_loader/bootstrap`。

### 1.2 progressive_loader（`core/progressive_loader.py`，1010 行）
**渐进加载三级**（类 docstring 142-151）：
1. `bootstrap()`（192-214）启动只解析 YAML frontmatter 建轻量索引 `_index`（`_scan_directory` 216-247，
   内置 `skills_root` + 外部 `external_root`=experience/skills，153-164）；
2. `get_full_content()`（429-453）按需读完整 SKILL.md，带 `_content_cache`；
3. `execute()`（505-660）执行时才动态导入 `skill.py`（`_load_module` 727-790，`_module_cache`）。
- `get_loader()`（975-987）全局单例且**自动 bootstrap**（修复 2026-11-11「无人调 bootstrap → 工具清单恒空」）。

**SKILL.md frontmatter 元数据字段**（`SkillMetadata` dataclass 31-56 + `_parse_frontmatter` 249-340）：
`name/description/version/author/tags`、`parameters`（JSON Schema）、`operation_targets`（operation→必有目标参数契约，
支持 `"*"` 通配，920-927）、`usage`（出错 JIT 注入的调用须知）、Harness 元数据：
`risk`（read/write/exec/network）、`path_arg`、`url_arg`、`timeout`、`retry`、
`op_semantics`（`idempotent|conditional|once`，非法值丢弃走 risk/retry 推导兜底 once，296-311）、
`stage`（plan/execute/both）。枚举硬校验：`VALID_RISKS`/`VALID_STAGES`（27-28），非法值 raise → bootstrap 跳过该技能（279-287）；
`timeout/retry` 非整数 raise（289-293）；缺 `risk`/`operation_targets` 仅 warning（313-320）。
实例：`file_operations/SKILL.md` frontmatter（risk: write、op_semantics 六操作、path_arg: path、timeout: 60、retry: 0、stage: both）。

**注册中心查询 API**（395-427，注释「阶段二：注册中心查询 API」）：
- `get_by_stage(stage)`（397-403）：plan → stage∈{plan,both}；剔除 `_disabled`；
- `get_by_risk(risk)`（405-410）；`get_guard_meta(name)`（412-427）：给 ToolGuard 的元数据切片，
  未注册/已下架返回 None → UNKNOWN_SKILL；
- 另有 `match/match_by_tags/get_metadata/get_all_metadata/get_schemas/get_skill_list_str`。

**execute() 管线**（505-660）：摘 `_op_ctx`（521）→ `tool_guard.begin` 单检查点（526，拒绝返回
`SkillResult(error_code=deny code)` 并打 `guard_deny` JSONL，528-542）→ 阶段八写操作意图日志
（`open_journal` 570-598，按 `op_semantics` 三决策：execute / `REPLAY` 直接回放上次结果 599-610 /
`AMBIGUOUS` 返回 `AMBIGUOUS_SIDE_EFFECT` 611-623）→ 阶段五瞬态重试（625-649：`attempts=1+meta.retry`，
只重试 `EXEC_FAILED`/未分类，线性退避 `0.5*(i+1)`，耗尽归一 `EXEC_FAILED`）→ `close_journal`（654-659）
→ `_done`（544-564：`_stamp_error_code` + `guard.finish` + `duration_ms` 挂 metadata + `run_log("tool_call")`）。

**热插拔（阶段七）**：
- `register_skill_executor(name, executor)`（998-1000）→ `register_executor`（474-482）；executor 优先于动态模块
  （`_invoke` 691-700）；消费于 `tests/test_agent/test_hotplug.py`（无生产调用点，grep 仅测试命中）；
- `disable_skill/enable_skill`（1003-1010 → 486-503）：下架进 `_disabled` 集合 → guard 白名单同步拒
  （`get_guard_meta` 415）、prompt 注入剔除（`get_skill_list_str` 849-850）、模块缓存清除；
- **mtime reload**（747-766）：`_load_module` 记录 `skill.py` 的 `st_mtime`（`_module_mtimes`），缓存命中但
  mtime 变化 → `importlib.reload` 热重载，失败回退旧模块；显式 `reload(name)`（792-825）清内容/模块缓存并重解析 frontmatter。

**结构校验与分类器**：
- `validate_params_structure`（897-935）：按 `operation_targets` 契约校验必有目标参数（未声明契约不拦）；
  TC-S16-04 现场（模型内联大文件致 params 崩坏）防线。
- `classify_params_problem`（938-946）：「不是 JSON 对象」→ `INVALID_TYPE`，其余 → `MISSING_PARAM`。
- `classify_tool_error`（949-961）：error 文案「缺少…参数」→ `MISSING_PARAM`，「未找到」→ `UNKNOWN_SKILL`；
  `_stamp_error_code`（964-968）失败且无 code 时补。
- `filter_skills_by_policy`（868-894，纯函数）：见 §4 stage 白名单。

## 2. ToolGuard（`app/agent/skills/guard.py`，366 行）

### 2.1 begin() 五道关卡精确顺序（182-257；docstring 7-13 同）
| # | 关卡 | 拒绝 error_code | 证据 |
|---|---|---|---|
| 1 | 注册表白名单（`get_guard_meta` None，含已下架） | `UNKNOWN_SKILL` | guard.py:190-196 |
| 2 | 结构化 schema 校验：`operation_targets` 契约 + 类型 | `MISSING_PARAM` / `INVALID_TYPE`（classify_params_problem，200-208）；`_check_types` 类型不符 → `INVALID_TYPE`（209-211） | guard.py:198-211 |
| 3 | 参数级约束：safe_path / safe_url | `PATH_ESCAPE`：路径含 `..`（75-84）或系统敏感绝对前缀 `/etc,/usr,/bin,/sbin,/System,/Library,/proc,/sys,/dev,/root,/private`（28-31, 85-89）；URL 非 http/https（93-101） | guard.py:213-221 |
| 4 | 工具级连续失败熔断 | `CONSECUTIVE_FAILURE`（223-245） | guard.py:223-245 |
| 5 | 风险门 | `RISK_DENIED`：`tool_approval_mode=="deny"` 且 risk∈{write,exec,network} | guard.py:247-254 |

细节：路径收集 `_collect_paths`（55-72）= path_arg + 批量 `files/edits/paths` 的 path + `dest` + `from`；
未知参数键**一期仅 warning 放行**（118-122），`_INJECTED_KEYS=(task_path, session_id, project_name)` 跳过告警（35）；
类型检查保守放行可 coerce 形态（数字字符串等），string 声明收到 dict/list = 结构崩坏拦截（144-166）。

### 2.2 熔断分桶 + 半开冷却（2026-12-09 契约）
- **分桶**：`_fail_counts: dict[tool_name→count]` 按工具名独立计数（173），与调用级同 call_key≥3 并存互补（223 注释）。
- **finish()**（259-302）：ok=True 清零；**豁免失败不计数**（279-283）；其余累加，达 `tool_consecutive_fail_limit`
  开拒绝窗 `_open_until[name] = _cooldown_deadline()`（286-290）。
- **豁免规则 `_is_exempt_failure`**（319-338）：
  1. `error_code == "AMBIGUOUS_SIDE_EFFECT"` 恒豁免（322-323）；
  2. 配置 `tool_fail_exempt_codes`（逗号分隔；默认 `"AMBIGUOUS_SIDE_EFFECT,MISSING_PARAM,INVALID_TYPE,PATH_ESCAPE,EXIT_NONZERO"`，
     config.py:205-208）命中豁免（325-334）；
  3. detail 文案兜底（335-338）：前缀 `exit_`（`_EXEMPT_DETAIL_PREFIX`，guard.py:42）或包含
     「文件不存在」「任务目录外的脚本」（`_EXEMPT_DETAIL_CONTAINS`，guard.py:43）。
- **半开探测**（begin §4，223-245）：计数达阈值后开拒绝窗（`_cooldown_deadline`，311-317：
  `tool_consecutive_fail_cooldown` 秒，默认 120；`<=0` → `float("inf")` = 永久熔断=旧行为，不展示倒计时）；
  窗内拒 `CONSECUTIVE_FAILURE` 并附「冷却 Ns 后自动放行一次探测」（236-243）；冷却到期放行**一次探测**：
  探测失败由 finish 刷新窗口、成功清零——工具不再焊死到进程重启（244-245 注释）。
- 现场依据：`tests/test_agent/test_breaker_half_open.py`（新文件）docstring：session_1795066602864 11-25 首跑，
  sandbox 2 次「假失败」（`文件不存在: run_tests.py` + `exit_1`）攒满阈值 → 正确形状 pytest 被连拒 2 轮（TC-S16-15）。
- **审计**：`finish` 返回事件 `{event:"tool_call", tool, ok, error_code, detail(≤300), duration_ms, ts}` 进
  环形缓冲 `deque(maxlen=1000)`（172-178, 292-301）；`get_audit_events`（345-347）；单例 `tool_guard`（366）。
- 配置：`tool_consecutive_fail_limit` 默认 2（config.py:196-199）、`tool_consecutive_fail_cooldown` 默认 120（200-204）。

## 3. 结构化 error_code 协议全集与 correction 回注

### 3.1 全集（`core/base_skill.py:13-27` `TOOL_ERROR_CODES`，13 个）
`MISSING_PARAM`（缺必填/目标参数）、`INVALID_TYPE`（params 非对象/类型不符）、`UNKNOWN_KEY`（一期仅告警未启用拒绝）、
`TRUNCATED_JSON`（输出截断 JSON 残缺，预留）、`UNKNOWN_SKILL`（未注册）、`PATH_ESCAPE`（路径/URL 逃逸）、
`TIMEOUT`、`EXEC_FAILED`（执行期异常兜底）、`CONSECUTIVE_FAILURE`（熔断）、`RISK_DENIED`（风险门）、
`AMBIGUOUS_SIDE_EFFECT`（崩溃残留写操作待核验）、`SYNTAX_ERROR`（.py 写前 ast.parse+ruff F821 拦截，坏内容不落盘）、
`EXIT_NONZERO`（进程真跑退出码非零=业务结果≠工具故障）。
载体：`SkillResult.error_code`（base_skill.py:30-38）。
主要产出点：guard `_deny`（guard.py:46-52）；loader 分类器（§1.2）；sandbox 非零退出（sandbox/skill.py:212-224）；
file_operations `_validate_python_syntax`（file_operations/skill.py:57，写 912-914 / edit 1099-1102）；
`main_graph._execute_with_timeout` 超时 → `TIMEOUT` 并补 `tool_guard.finish`（main_graph.py:2529-2563）。

### 3.2 透传链与 correction 回注
- 透传：`loader._done` → `SkillResult.error_code` → `main_graph` `execution_result["error_code"]` → `last_error_code`
  （main_graph.py:1997-1998；1599 初始化）→ planner `last_error_code`。
- **`planner._build_correction_hints`**（planner.py:1038-1131）：`code_hints` 字典按 code 给修正策略，覆盖
  MISSING_PARAM/INVALID_TYPE/UNKNOWN_KEY/TRUNCATED_JSON/PATH_ESCAPE/TIMEOUT/UNKNOWN_SKILL/CONSECUTIVE_FAILURE/
  RISK_DENIED/AMBIGUOUS_SIDE_EFFECT/SYNTAX_ERROR/EXIT_NONZERO（1048-1104）；字符串兜底「文件不存在」（1109-1115，
  引导直接 write 创建、勿先 read）「缺少 path 参数」「缺少…参数」（1116-1125）；`EXEC_FAILED` 通用分支（1126-1130）。
- 注入点：planner prompt 组装（908-927）`## 上一步执行失败` 段（错误代码/错误信息/执行结果/`correction_hints`）；
  `MISSING_PARAM` 或「缺少…参数」→ JIT 注入全量 schema+调用须知 `_skill_schema_hint`（912-914, 927）。
- **坏计划拦截前移**：planner `_refresh_params_invalid`（1023-1036）标记 → `main_graph.build_plan_interception`
  （main_graph.py:32-46）不进执行直接走 correction（1917-1930）。
- 登记检查单：`docs/reference/error-codes.md` §7（144-173）：新增 code → `TOOL_ERROR_CODES` + 表 + correction 分支 + 测试。

## 4. 权限与安全限制

### 4.1 `app/security/input_guard.py`（82 行）
- 长度上限 `INPUT_MAX_LENGTH`（默认 100000，行 11）；禁止命令 `FORBIDDEN_COMMANDS`（默认 `rm -rf,shutdown,reboot,mkfs`，13-14）；
  危险关键词 `DANGEROUS_KEYWORDS`（16-17）；`check()` 19-46。
- **2026-11-10 移除 SQL 注入/XSS 正则穷举**（42-46 注释：误杀 Markdown `#`/CREATE 等词；入库参数化+前端转义）；
  `_check_sql_injection/_check_xss` 仅留测试（48-75）。
- 接线：`app/api/v1/endpoints/agent.py:92`（单例）、167（非流式 execute）、250（SSE 流最前端，拒绝→`error` 事件）。

### 4.2 `app/security/output_guard.py`（108 行）
- 敏感信息正则（api_key/password/secret/token/sk-/ak-，10-17）：`check` 19-34、`mask_sensitive` 36-49、`sanitize_html` 51-56。
- **`mask_server_paths`**（67-94，2026-11-25 用户反馈）：① 任务目录绝对前缀（`get_tasks_dir()`，本地/生产同规则）→ 相对 `tasks/`；
  ② 服务器根前缀剥除（`_SERVER_ROOTS` 59-65：`/www/wwwroot/aiagent/`、`/www/wwwroot/`、`/www/`、`/home/ubuntu/`、`/root/`，长→短）。
  **只在前端可见出口调用，模型执行上下文与 DB 保持原路径**（77-78 注释）。`mask_server_paths_deep`（96-108）递归 dict/list/tuple 键值。
- 出口接线（agent.py）：232 非流式 execute 结果、381 SSE 实时 step 事件、468 `complete` 事件、492 `error` 事件、976 get-session 回放 messages。
  （TESTCASES TC-S8-09 有 10 例测试；tests/test_api/test_path_mask.py）

### 4.3 沙箱
**`app/agent/skills/sandbox/skill.py`（233 行，实际执行路径）** —— restricted 模式（docstring 1-16：本机与生产均无 Docker）：
- 无 shell：`subprocess.run(argv=[...])`（170-179），stdin=DEVNULL（177）；`-I` 隔离模式跑 `code`（165）；
  `file` 模式 `-E -s` + `-c/runpy` 包装（`_build_file_argv` 86-108，保证 `import app` 与同目录 import 都可导入，2026-11-25 生产修复）。
- **路径锚定**：`file` = `(workdir/file).resolve()`，必须 `startswith(workdir.resolve())`，否则「禁止运行任务目录外的脚本」（155-159）；
  workdir 解析 `_resolve_workdir_async`（60-83）：task_path → session 的 task_path → 兜底 `tasks/sandbox`，均锚定在 `get_tasks_dir()` 内。
- **超时**：默认 30s / 上限 60s（30-31，clamp 135-139），`subprocess.TimeoutExpired` → `timeout: 执行超过 Ns 被终止`（183-188）；
  stdout 8000 / stderr 4000 截断（32-33, 196-197）。
- **缓存外置** `_build_env`（36-57）：HOME 锁任务目录但 `PIP_CACHE_DIR`/`XDG_CACHE_HOME` 外置到
  `$TMPDIR/aiagent_sandbox_cache`、`PYTEST_ADDOPTS=-p no:cacheprovider`（2026-11-25 .cache/pip 污染修复）。
- 非零退出：error 带 stdout 尾部 + `error_code="EXIT_NONZERO"` 不计熔断（208-224）。
- **`app/security/sandbox/docker_sandbox.py`（DockerSandbox）：grep 全仓无引用（app/tests 仅定义文件命中），疑为未接线的备用实现**（代码审读；2026-12-19 已删除）。

### 4.4 `skills/file_operations` 路径锚定规则
- `get_tasks_dir()`（skill.py:183-209）优先级：`TASKS_DIR` 环境变量 > `LOCAL_STORAGE_PATH` > `{项目根}/tasks`；
  `get_project_root()` 163-180（PROJECT_ROOT 环境变量或模块路径推断）。
- `_is_safe_path`（299-308）/`_is_safe_read_path`（310-319）：`Path(file_path).resolve().is_relative_to(tasks_dir)`，
  异常一律 False。调用点：647（create）、908（write）、1077/1188（read）、1293/1341（delete 等）、
  1566/1572（move src+dst）、1680（`_resolve_safe`）；相对路径基于任务目录（`_resolve_move_path` 1546-）。
- 写前语法闸 `_validate_python_syntax`（57；ast.parse + ruff F821）→ `SYNTAX_ERROR`（912-914 write、1099-1102 edit），坏内容不落盘。
- 会话级锚定：`get/set_allowed_project_root`（214-246，SessionContext 的 `task_path`）。

### 4.5 stage 白名单（规划期只读）
- `filter_skills_by_policy`（progressive_loader.py:868-894）：`stage="plan"` → stage∈{plan,both} **且 `risk=="read"`**
  （write/exec/network 不进规划 prompt）；`stage="execute"` → stage∈{execute,both}；`stage=None` 不过滤（防白名单切断合法规划）；
  `deny_risks` 黑名单任何 stage 都生效。
- 消费：planner `_create_plan_with_llm`（规划早期，todos 未建）用 `stage="plan"`（planner.py:1595-1596）；
  执行期规划/动作用 `stage="execute"`（planner.py:706、901）；schema 注入取 `get_by_stage("execute")`（844-851）。
  注：guard 本身**不校验 stage**（白名单只在 prompt 注入层过滤——模型理论上仍可提名 plan 期技能，执行走 guard 其余关卡）（代码审读）。

### 4.6 tool_deny_risks / APPROVAL_MODE
- `tool_deny_risks`（config.py:214-217）：逗号分隔风险级黑名单（如 `network,exec`），默认空不过滤；
  `_load_deny_risks`（progressive_loader.py:855-865）→ `filter_skills_by_policy`。
- `tool_approval_mode`（config.py:192-195，validator 231-238 限 `auto|deny`，默认 `auto`）：
  `deny` 时 guard 第 5 关拒 risk∈{write,exec,network} → `RISK_DENIED`（guard.py:247-254）。
  注意命名：**代码/配置字段是 `tool_approval_mode`（pydantic-settings 环境变量 `TOOL_APPROVAL_MODE`）；
  「APPROVAL_MODE」只出现在注释/文档**（guard.py:13、base_skill.py:23、error-codes.md §7）。`.env` 未设置该项（grep 空）。

### 4.7 管理员角色权限
- `app/api/deps.py`：`get_current_admin_user`（≈188-197）：`current_user["role"] != "admin"` →
  `InsufficientPermissionsException(detail="需要管理员权限")`（403 `INSUFFICIENT_PERMISSIONS`）；别名 `CurrentAdminUser`（207）。
  认证三件套：`CurrentUser`（206）/`OptionalCurrentUser`（208）/`CurrentAdminUser`（207）；401 抛 `UnauthorizedException`/`InvalidTokenException`（130/139/146/154）。
- **使用点仅 `app/api/v1/endpoints/users.py`**（grep 计数 5 处命中：users.py 4 + deps.py 1）：
  `get_users` 用户列表（44）、`admin_update_user`（206）、`delete_user`（228）。
- 错误码对照：`docs/reference/error-codes.md` §3（deps 401/403 表）。

### 4.8 用户级 API key（DeepSeek）
- 存储：`users.deepseek_api_key`（app/models/user.py:156）。
- 机制（`app/agent/llm/user_api_key.py` 全文）：每 turn 开始按 session→user 查 key 放 `contextvars.ContextVar`
  （asyncio task 隔离、多用户并发不串）；`load_user_deepseek_key`（session→user join，查不到/失败回 `''`）、
  `apply_turn_user_api_key`、`get/set_user_api_key`、`mask_key`（`sk-***3456` 式）、
  `validate_deepseek_key`（DeepSeek `GET /models` 验证，网络异常也拒存）。
- 注入：`factory.py:170-173` 选型时读用户 key 注入 `ChatRequest.api_key`；`router.py:44-52` 系统无 `DEEPSEEK_API_KEY` 时回落用户 key。
- 端点（users.py）：`GET /profile/llm-key`（73-88，只回掩码）、`PUT /profile/llm-key`（91-123，先验证后存，
  空串=清除回落系统 key；验证失败以 200+error 返回防前端丢 message）；路由注册顺序约束见 125-127 注释。

## 5. search 技能 2026-12 未提交大改（+401 行）

git 证据（`git diff --stat app/agent/skills/search/`）：
`search/SKILL.md | 14 +-`、`search/skill.py | 401 +++...`；合计 2 files changed, 382 insertions(+), 33 deletions(-)。

改了什么（对比 diff 前后 + 现文件）：
1. **从 LLM 假搜索 → 真联网搜索**：旧输出 schema `{"title","description","score"}`、engine enum `[default, google, baidu]`
   （diff 删除行）；新：必应结果页抓取+解析真标题/URL/摘要（`_BING_URL=cn.bing.com/search` 25、`parse_bing_results` 51-74 解析
   `li.b_algo`、`_decode_bing_url` 37-48 还原 base64 跳转链接），LLM 只作离线兜底（`engine` enum 改 `[default, llm]`，
   仅显式 `engine=llm` 才走兜底，100-102）。
2. **多路召回流水线**（execute 100-187）：原 query 路先发起（`asyncio.ensure_future` 105）∥ 今日头条热榜
   （`_fetch_hot_topics` 209-225，公开 JSON 免 key，2s 超时）→ LLM `_rewrite_queries`（227-281）产出
   ≤6 条补充查询 + 热榜命中词条（插队第 2 路）+ `is_news` 判定 → 新闻类额外加今日头条信息流一路
   （`_search_toutiao` 349-402，so.toutiao.com/search 无反爬）→ 各路**错峰 0.12s** 发起防引擎降质
   （`_search_staggered` 336-347，注释记录 0.25→0.12 优化与任务141 生产实测降质递减）→ 轮询交织合并 + URL 去重（148-163）。
3. **LLM 质量筛选**（`_filter_results` 283-316）：筛掉词典/百科词条页与导航噪音，4s 超时保护、失败/筛空原样交付（宁滥勿缺）；
   外加确定性过滤 `baike.baidu.com/item/`（331-334）。
4. **查询词规则**（SKILL.md usage + `_rewrite_queries` prompt 237-257）：只用当前问题关键词（删历史话题词）、最小词集、
   首词须非词典收录复合词、证券主体两段式 `主体 + site:quote.eastmoney.com`（防拆成单字/地名，实测 5/5 命中）、
   时间锚点/主题拆解/维度补充。
5. **返回结构升级**（176-187）：`data = {query, results:[{title,url,snippet}], engine:"bing", source:"web"|"llm", count, queries}`；
   `source` 是返回字段不是入参（SKILL.md description 明示）。
6. SKILL.md 同步：description 重写（真联网语义）、usage 重写、engine enum、输出示例（diff +14 行块）。
7. 『代码审读，未实测』`_search_toutiao` 的 except 分支返回 `[], "", False` 三元组（400-402，疑似从
   `_rewrite_errors` 复制残留，日志文案也错写 `rewrite failed`）——该形态会被 gather 合并循环
   `b[i].get("url")`（160）触发 AttributeError → 外层 except 降级 llm 档；即头条路内部异常会静默降级整条 web 检索。

## 附：关键测试
- `tests/test_agent/test_breaker_half_open.py`（新）：熔断豁免/半开探测全契约（TC-S16-15）。
- `tests/test_agent/test_hotplug.py`：register_skill_executor/disable/enable。
- `tests/TESTCASES.md` TC-S8-07/08（guard 五关卡、熔断+审批门）、TC-S8-09（mask_server_paths 10 例）。


---

# 附录 B：RiffCode（AiAgent_backend_langgraph）观测、评审与可观测 — 实现梳理笔记

> 证据口径：`文件:行号` 均为本次实读/grep 所得；无法实证的条目显式标『未验证』。
> 项目根：`/Users/darrenqi/程序/AiAgent/AiAgent_backend_langgraph`

---

## 1. 四轨可观测

### 轨 A：loguru 日志（request_id 贯穿、[LLM] 打点）

- **request_id 贯穿**：`app/utils/logger.py:32-42` — loguru patcher `_patch_request_id` 从 contextvar 懒加载 `get_request_id()` 注入每条 record 的 `extra.request_id`（取不到回填 `"-"`）；`app/utils/logger.py:46-52` 日志格式含 `[{extra[request_id]}]`；文件输出 rotation 10MB / retention 30 days / zip（`app/utils/logger.py:71-80`）。
- **request_id 来源**：`app/middleware/request_id.py:23`（`request_id_ctx` ContextVar）、`:68-81` 中间件 set/reset + 响应头 `X-Request-ID`；另有 `app/api/middleware/request_middleware.py:25-27` 也生成 `X-Request-ID`——两处中间件并存，哪个在生产生效『未验证』（2026-12-19 已收口：生效者为 `app/middleware/request_id.py`，request_middleware.py 已删）。
- **[LLM] 打点**：`app/agent/llm/factory.py:225-244` — `_do_chat` 内 `perf_counter` 计时 `_latency_ms`（:193-195），loguru `info(f"[LLM] model={..} provider={..} latency_ms={..} prompt_tokens={..} completion_tokens={..} cost={..}")`（:234-238），同一处并写 JSONL `llm_call`（:239-242）。打点失败只降级不阻塞（:243-244）。grep `[LLM]` 全 app/ 仅此 1 处。

### 轨 B：execution_nodes 落库（meta_data 含 duration_ms/error_code/request_id）

- **表/模型**：`app/models/execution_node.py:18,57` — `ExecutionNode`，`__tablename__ = "execution_nodes"`。
- **唯一写入函数（谁写入）**：`app/agent/graphs/main_graph.py:641-749` `_save_execution_node(...)`——含 sessions/tasks 表补建（:684-729），`ExecutionNode(..., meta_data=meta_data)` 落库（:731-746）。
- **三元组落库点**：`main_graph.py:2030-2052`（node_type=`next_moves`，每个执行步之后）：`meta_data={"loop_index", "duration_ms": execution_result.get("duration_ms"), "error_code": execution_result.get("error_code"), "request_id": get_request_id()}`。
- **duration_ms/error_code 来源链**：
  - `app/agent/skills/core/progressive_loader.py:544-564` `_done` 统一出口：`tool_guard.finish` 审计事件的 `duration_ms` 挂到 `SkillResult.metadata`，并 `_stamp_error_code` 补 error_code；
  - `main_graph.py:2707-2716` 把 `result.metadata.duration_ms` / `error_code` 合入 execution_result；
  - 超时路径 `main_graph.py:2544-2564`：`tool_guard.finish(..., error_code="TIMEOUT")` + 手工 `duration_ms=timeout*1000`。
  - `app/agent/skills/guard.py:264-298` `ToolGuard.finish` 返回审计事件（event/tool/ok/detail/duration_ms），注释明说「阶段六 → execution_nodes.meta_data 落库」（:270）。
- **其他 meta_data 落库点**（不含三元组）：`main_graph.py:1819`（loop_index/has_error_context）、`:1873`（reason/loop_index）、`:2276`（web_count）。
- **回放补字段**：`app/api/v1/endpoints/agent.py:789-802` — get-session 过程卡 next_moves 带 duration_ms/error_code、全类型带 created_at（从 meta_data 组装）。
- **测试证据**：`tests/TESTCASES.md:154`（TC-S12-07，🟡 手动核对，组装逻辑在 agent.py 闭包内无单测面）。

### 轨 C：JSONL run 日志 `app/agent/trace.py`（阶段六 Trace 最小闭环）

- **落盘路径**：`logs/runs/{session_id}_{ts}.jsonl`，一次 turn（execute 调用）一个文件（`app/agent/trace.py:36-39`；仓库根 = `parents[2]`）。turn 开始 `configure_run_log(session_id)`（trace.py:25-43；session_id 空→禁用 no-op），调用点 `main_graph.py:856-861`。`get_run_log_path()`（trace.py:46-48）测试/排障用。
- **事件类型与写入点**（grep `run_log(` 实证，共 3 类生产事件）：
  | 事件 | 写入点 | 字段 |
  |---|---|---|
  | `llm_call` | `app/agent/llm/factory.py:239-242` | model, provider, latency_ms, prompt_tokens, completion_tokens, cost |
  | `tool_call` | `app/agent/skills/core/progressive_loader.py:558-561`；超时补写 `main_graph.py:2552-2554`（error_code=TIMEOUT） | tool, ok, error_code, duration_ms, params=摘要 |
  | `guard_deny` | `app/agent/skills/core/progressive_loader.py:533-535` | tool, error_code, params=摘要 |
- **公共字段**：每条记录 `ts/event/request_id`（trace.py:58-65，request_id=get_request_id()）。
- **params 摘要策略**：`trace.py:70-81` `params_digest` — 只存键名排序前 20 + 序列化 size，不存全文（防日志爆炸，铁律见 trace.py:8-10）；异常回退 `{keys:[], size:-1}`。
- **降级铁律**：写失败仅 warning 不阻塞（trace.py:66-67）；初始化失败降级不落盘（:41-43）。
- **测试**：`tests/test_agent/test_trace.py`（7 例，:32/:40/:52/:81/:104）、`tests/test_llm/test_llm_trace.py:53`；TESTCASES TC-S14-09（`tests/TESTCASES.md:178`）、TC-S11-04（:142）。
- 设计出处：`docs/plans/tool-harness-upgrade.md:147-160`（阶段六 Trace 最小闭环计划）+ `:227`（2026-11-17 完成记录）。

### 轨 D：SSE `context_usage` 等事件

- **事件契约**：`docs/reference/api-spec.yaml:223-227` — 框架级 `start/heartbeat/stopped/error/complete` + on_step 透传 `planning/resumed/todos/todo_start/todo_complete/thought/next_moves/observation/project_tree/final_summary/context_usage/checkpoint_error`（共 17 种）；「先落库再推终态事件」（:229）。
- **context_usage 推送点 1（step 级实时）**：`main_graph.py:1768-1777` — payload：`used`（=max(上轮 floor, 真实 peak_in)，无真实值回退 max(floor, 估算)）/ `max` / `ratio` / `compress_count` / `step` / `used_est`（纯估算口径）/ `billed_*` / `last_in`；used 取值逻辑 :1756-1767（`_ctx_peak` 只收真实峰值，防估算污染下一轮 floor）。
- **context_usage 推送点 2（turn 收尾，finally）**：`main_graph.py:1200-1222` — `used=max(_ctx_peak, _ctx_floor, _tu.peak_in)`、`cc_ver=3`、`billed_*`、`last_in`；同时 `set_session_context(session_id, "context_usage", _payload)` 写会话 KV（:1220-1222）。
- **跨轮续读**：`main_graph.py:899-928` — 从会话 KV 读回：`cc_ver≥2` 才继承 compress_count（否则归零，:913-919）、`used`→下轮 floor（:920-921）、`cc_ver≥3` 才继承 billed_*（:922-926）。
- **回放出口**：`app/api/v1/endpoints/agent.py:920,965,979` — get-session 返回 `context_usage`。
- **前端消费（证据）**：`AiAgent_front/src/api/agent.js:32` 事件列表含 context_usage（及 human_*/danger_*）；工具栏渲染 billed/压缩次数/上下文水位（dist 编译产物同见）。

---

## 2. 评审机制

### 2.1 `app/agent/roundcap_judge.py`（30 轮上限裁判，68 行）

- **常量**：`NOTICE="已达30轮上限"`（:10，grep 全仓仅定义无调用点——『未验证』实际用途，疑似遗留）；`HINT="已达30轮上限,本轮强制结束;如需继续执行,请输入:继续执行"`（:12）。
- **`judge_continue(task, prior) -> bool`**（:14-29）：
  - 输入：用户新消息 `task` + 上轮状态 `prior`（前 500 字；失败收尾时前缀 `failed_error[:200]`，:50-51）；
  - 一次轻量 LLM 调用（`LLMFactory.chat`，model=None、strategy="cost"、temperature=0.1、max_tokens=80），prompt 要求只输出 `{"continue": true|false}`，正则抓 JSON（:18-24）；
  - 输出：bool；**解析失败/异常默认 True（继续）**（:24,:27-29）。
- **`cap_restore(sm, task, restored) -> (sm|None, restored)`**（:31-61）：
  - 触发条件：恢复态 且（`sm.iteration >= sm.max_iterations`（截断）或 `failed_error` 非空（失败收尾））（:40-43）；普通恢复态（如用户取消）不惊动 judge（:36 注释）；
  - 失败但全部 todo 已完成 = 无可续断点 → 丢弃、不惊动 judge（:46-48）；
  - judge_continue=True：截断则 `sm.extend_budget()` + `prepare_resume()` 续跑；False → 丢弃断点返回 `(None, False)`（:52-61）。
- **`cap_notice(result, state)`**（:63-68）：`state.context["_rounds_capped"]` 为真时给字符串终稿追加 HINT。
- **调用点**：`main_graph.py:428`（import）、`:958`（execute 恢复路径调 cap_restore）、`:1149` 与 `:2906`（cap_notice 追加进 result）；`_rounds_capped` 置位：`main_graph.py:434`（`_stop_result`，终止理由="达到最大迭代次数"）、`:1326`、`:1378`。
- **轮次预算**：`app/agent/execution_state.py:119-120`（max_iterations 默认 `AGENT_MAX_ROUNDS=30`，`_round_window=max_iterations`）、`:305-307` `extend_budget()`（max_iterations = iteration + _round_window）。注：`app/agent/state.py:37` 另有 max_iterations=15 的旧 StateManager——两套并存『未验证』哪个为现行主链（execute 用 execution_state 的 sm）。
- **测试**：`tests/test_agent/test_resume_checkpoint.py:101-198`（失败收尾续/弃 ×2、截断续/弃 ×2、非触发直通、restored=False 直通）。

### 2.2 `app/agent/graphs/nodes/guard.py`（安全守卫节点，107 行）

- `Guard.check_input(task)`（:22-37）：危险命令黑名单 `rm -rf/shutdown/reboot/mkfs/:(){ /fork()` 命中即拒（:73-79）；prompt 注入模式（"ignore previous instructions"、"系统提示" 等）仅 warning（:81-93）。
- `Guard.check_output(output)`（:39-55）：敏感数据正则（sk-…、api_key、password、≥16 位数字）只 warning 不拦截（:95-107）。（2026-12-19 已删）
- `Guard.check_skill`（:57-71）：禁 `shell_exec` 带 command。（2026-12-19 已删）
- **生产接线**：`main_graph.py:14`（import）、`:458`（实例化）、`:2734-2742` `_safety_check` 在 execute 入口调 `check_input`，不通过置 `state.error`。**`check_output`/`check_skill` 生产无调用点**（grep 仅定义 + 单测 `tests/test_agent/test_components.py:17-30`）——半接线，『已验证未接线』（2026-12-19 两者已删除）。
- ⚠️ 与 `app/agent/skills/guard.py` 的 `ToolGuard`（执行层五道关卡：白名单→契约/类型→safe_path/url→连续失败熔断→风险门）是两个不同类；后者才是工具执行闸（挂载点 `progressive_loader.py:526`，风险门 `skills/guard.py:247-254`）。

### 2.3 integrator 完成总结与『未完成/受限』硬规则

- **Prompt 硬规则**（`app/agent/graphs/nodes/integrator.py:16-53` `COMPLETION_SUMMARY_PROMPT`）：
  - 「建议下一步」必须输出、放正文最后（:34-36）；禁止"换检索词重查"类建议（:39）；
  - **「未完成/受限（如有）」节**（:41-46）：只依据「状态」非 ✅ 的待办或明确降级/取消/失败来写；「结果」是执行摘要节选，**不得把节选截断/缺少额外验证（未跑 CI、未做性能测试）当作未完成**；所有待办 ✅ 时省略本节；没有则省略、**不要编造**；
  - 联网检索必须"已知信息综述" + `[n]` 引用序号、禁编造序号（:29-32, :48-51）。
- **执行侧配套**（同文件）：
  - `_todo_status_line`（:238-267）：本轮没跑到的待办回退自身 status，标「⏭️ 本轮未执行」；禁止按位置 zip 错位（2026-11-25 生产事故注释 :244-248）；
  - summary 截断 600 字防"结果被截断"假未完成（:290-293）；search 类把检索网页条目带给总结（:294-307）；
  - 降级 `_generate_simple_summary`（:357-400）：`success = completed == total`；降级建议宁缺毋滥（:392-394）。
- **观察/主闸的"未完成"判定**（相关链路）：`main_graph.py:313`（承诺文件全在磁盘=已完成，缺失=未完成）、`:2228-2295`（工具成功但观察判未完成 ≠ 工具失败，进入重试；提到的文件没生成=未完成禁打勾）、`:2371-2378`（不强制假完成，带未完成原因重试）；planner 判定规则 `app/agent/graphs/nodes/planner.py:276-288`（禁"没跑 npm build"判未完成等硬规则）。

---

## 3. 离线评测

### 3.1 分工

| 组件 | 定位 | 证据 |
|---|---|---|
| `run_golden.py` | **函数级回归门禁**：`pytest tests/ -q` 全量；allowlist 豁免；退出码 0=无新增失败 / 1=新增失败 | run_golden.py:39-72 |
| `run_eval.py` | **任务级质量门禁**（LLM-as-judge）：replay 历史 session 或 run 模式主动跑新任务（需 :8000 + 鉴权）；退出码 0/1/2 | run_eval.py:2-28, :102-127, :150-154 |
| `tests/GOLDEN.md` | 黄金集规则：铁律 5 条（先红后绿/每次跑全量/豁免唯一入口/清单只能变短/隔离比跳过安全） | GOLDEN.md:23-33 |
| `tests/TESTCASES.md` | 人话版场景清单（TC-场景-序号，17 场景/130 用例，✅自动/🟡手动/⏸隔离/✍待补标记） | TESTCASES.md:3-10 |
| `evals/` | case YAML（cases/smoke.yaml、cases/ci.yaml）+ thresholds.default.yaml + cache/judge + reports | evals/README.md:62-70 |

- 两者并列互不替代（`evals/README.md:6-7`）；evals case 用 `source:` 回链 TESTCASES.md 编号，不自动解析（README:82）。
- 评测代码链：`app/eval/` collectors（db_collector/trace_collector 只读采集）→ `metrics.py`（M1-M18 纯函数）→ `thresholds.py` → `judge/`（prompt/client/cache）→ `merge.py` → `aggregate.py`+`report.py` → `pipeline.py`（README:72-74）。
- 数据来源与缺口表：`evals/README.md:87-96`（todos 不落库靠 judge 补；JSONL 被清 → `incomplete_data=true` 跳过对应阈值；LoopDetector 语义离线复刻有偏差阈值留裕度）。
- 维护规则（README:76-85）：先补 case 再改；阈值调整须 commit message 说明依据；judge 稳定性 = temperature 0 + trace 哈希缓存 + PROMPT_VERSION 变更加一使缓存失效。

### 3.2 LLM-as-judge 评分维度与门禁

- **5 维 rubric**（`app/eval/judge/prompt.py:15-20`）：`plan_quality` 计划合理性 ｜ `step_efficiency` 步骤冗余 ｜ `tool_selection` 工具选择 ｜ `result_completeness` 结果完整性 ｜ `error_recovery` 失败恢复；1-5 整数分（5=优秀…1=严重缺陷，:135）。输出 schema（:22-30）：scores / issues（severity high|medium|low）/ optimization_suggestions（≤3 条）/ rationale。
- **judge 输入** = `build_trace_digest`（:110-126）：任务 + 最终回答 + 客观指标快照 + 事件流摘要（llm_call/tool_call/guard_deny 计数）+ 过程节点序列（head 40 + tail 20 压缩，:68-78）。
- **调用**（`app/eval/judge/client.py:46-53`）：LLMFactory，strategy="cost"、temperature=0、max_tokens=900；JSON 解析失败 retry 1 次，仍失败 → `JudgeResult(status="error")` 交 merge 降级（client.py:1-5）。
- **缓存**：`app/eval/judge/cache.py:22` cache_key = session_id + digest 哈希 + PROMPT_VERSION（`prompt.py:13` "v1"）；落 `evals/cache/judge/`（README:68）。
- **门禁合并**（`app/eval/merge.py:32-93`）：
  - 硬阈值层：任一 hard 违规 → fail（`evals/thresholds.default.yaml:3`）；soft 只进报告不进门禁（:32-35）；
  - rubric 通过 = 均分 ≥ `rubric.min_avg`（默认 3.0）**且**无 high issue（merge.py:49-57）；
  - verdict：`fail` / `pass` / `pass_unverified`（judge skipped/error 且非 --require-judge）；`--require-judge` 下 judge 不可用即 fail（merge.py:63-75）；
  - `optimizable`：judge 给了建议 / 有 soft warning / fail 但违规项属可调优类 `_TUNABLE_METRICS`（merge.py:77-86, :15-29）。
- **默认硬阈值**（thresholds.default.yaml:5-35）：max_prompt_tokens 60000、max_llm_calls 40、max_cost 0.5、max_step_actions 30、max_iterations 15（对 AGENT_MAX_ROUNDS 30 留裕度）、max_tool_failure_rate 0.15、max_guard_deny_rate 0.2、require_completed true、max_journal_anomalies 0 等。优先级：case 内 thresholds > thresholds.local.yaml > default（:2）。

### 3.3 golden_allowlist.txt 豁免规则

- 唯一豁免入口，格式 `tests/...::test_name   # 失败原因（必写）`（`tests/GOLDEN.md:28-39`）；**禁止为过门禁把新失败随手加清单**、清单只能变短（GOLDEN.md:29-30）。
- `run_golden.py:26-36` 解析（`#` 后原因必取）；:57-64：不在清单的 FAILED = 新增失败 → 退出码 1 并提示"先补测试用例→修复→全绿"；清单内用例转绿 → 提示移除。
- 当前清单为空 = 全量必须全绿（`tests/golden_allowlist.txt:1-3`）。
- `run_golden.py --fast` 跳过真实 LLM 测试 `tests/test_agent/test_agent.py::test_execute_creates_flask_blog`（run_golden.py:21-23）。

---

## 4. 用量与计费观测

### 4.1 BudgetManager（预算）

- `app/agent/llm/budget_manager.py:31-106`：日/月限额（env `BUDGET_DAILY_LIMIT=10.0` / `BUDGET_MONTHLY_LIMIT=100.0`，:37-38），状态机 NORMAL/WARNING(80%)/DEGRADED(95%)/EXHAUSTED(100%)（:57-69）；`check_budget`（:50-74）、`record_usage`（:76-79）、日/月自动重置（:86-96）、`BUDGET_REJECT_ON_EXHAUSTED`（:41）。
- 挂载与调用：`factory.py:84` 实例化；每次 chat 前 `check_budget(estimated_cost)`（:175-179，估算 = (in+out)/2×1000，超额抛 "预算不足"）；返回后 `record_usage(result.cost)`（:246）；`get_budget_status()`（:265-267）。

### 4.2 factory usage（本 turn 用量累计）

- `app/agent/llm/factory.py:11-54`：`_usage_scope` ContextVar + `_TASK_USAGE` 按 scope 累计 `{prompt_tokens, completion_tokens, cost, calls, peak_in}`（真实 usage 回写 :210-218；`_LAST_USAGE` 最近一次 :219-221）；真实 prompt_tokens 校准 tiktoken 估算 `calibrate`（:203-209，此前生产零调用点）。
- API：`set_usage_scope / reset_task_usage / get_task_usage / get_last_usage`（:32-54）。turn 开始 `main_graph.py:850-852` 设 scope + 清零。追踪失败绝不影响调用（:222-223）。

### 4.3 会话计费字段（billed_*）

- 三元组 `billed_in / billed_out / billed_cost` = **会话累计**（KV 基数 + 本 turn，跨轮不归零，2026-11-14 用户定）：`_billed_payload` `main_graph.py:1227-1237`。
- 跨轮续读基数：`main_graph.py:903-926`（cc_ver≥3 才继承 billed_*，更旧从 0 起算）；step 实时事件与 turn 收尾共用同一公式（:1215、:1775）。
- 测试：`tests/test_agent/test_session_billing.py:55-110`（跨轮累加 + 口径纯函数）。

### 4.4 context_usage 双口径

1. **上下文水位口径**：`used` = 真实 usage 单请求峰值（provider usage peak_in，接续上轮 floor），无真实值回退 count_tokens 估算——估算值单列 `used_est`（`main_graph.py:1756-1776`）；turn 收尾 `used=max(_ctx_peak, _ctx_floor, _tu.peak_in)`（:1200-1204）。`compress_count` 仅计 100% 硬限压缩（cc_ver≥2，:913-919）。
2. **计费口径**：`billed_*` = 会话累计（cc_ver=3），与 factory `_TASK_USAGE` 本 turn 累计并存，用途=对账 DeepSeek 后台账单（`factory.py:14-15` 注释）。
- 前端 tooltip 语义（证据）：「上下文=发给模型的单请求真实占用（含提示词与技能清单）；已计费=本会话累计 input+output（未扣缓存折扣）」——见 AiAgent_front dist 编译产物，源码精确位置『未验证』。
- 评测侧消费：`app/eval/collectors/db_collector.py:76-80`（读 KV billed_* 作 cost 回退口径）、`app/eval/metrics.py:153`。

---

## 5. 人机协作事件（human_input_requested / danger_approval_*）

- **本仓库（LangGraph 后端）无实现**：grep `human_input_requested|danger_approval|human-input` 于 app/ = 0 命中；全仓唯一提及 `docs/harness-engineering-interview.md:75`（面试陈述文档，描述"事件族支持人工介入与危险操作审批，超时有独立语义"）。
- **实际实现在 AutoGen 后端**（兄弟目录 `AiAgent_backend_autogen/`）：
  - `agents/hitl.py:58-80` `wait_reply` → `ctx.emit("human_input_requested", {task_id, prompt, question, mode, timeout})`、回答后 `human_input_answered`；超时按模式兜底（步步确认→自动继续；收尾确认→自动结束，绝不挂死）；
  - `agents/hitl.py:120-150` `wait_danger` → `danger_approval_requested`（question/reason/preview/timeout）→ `danger_approval_answered`；超时 `danger_approval_timeout`（default=deny，绝不放行）；
  - `api/routers/agent.py:297-309`：GET/POST `/agent/human-input`（挂起确认查询 / 确认回传 body {task_id, answer}）；`api/sse.py:196` 透传日志。
- **前端消费**：`AiAgent_front/src/api/agent.js:32`（事件列表含 human_input_requested/answered/timeout、human_message、danger_approval_requested/answered/timeout）+ :224-262 监听；确认卡组件 hitl/danger-approval 接线（dist 同见）。
- **本仓库最接近的机制**：
  - 风险门：`app/core/config.py:192-195` `tool_approval_mode`（auto=放行留钩 / deny=拒绝 write/exec/network），落地 `app/agent/skills/guard.py:247-254`（RISK_DENIED）；计划文档明说「interactive 审批二期（需 HITL 桥）」（`docs/plans/tool-harness-upgrade.md:19`）；
  - `app/agent/graphs/supervisor_graph.py:280-290` `should_human_confirm`（delete/drop/shutdown/reboot/send_email 需人工确认）——**全仓 grep 无调用点，未接线**（是否有测试覆盖『未验证』）。

---

## 附：一次失败调用的三角定位（trace.py:3-6 设计意图）

DB `execution_nodes`（步骤/参数/meta_data 三元组）× `logs/runs/*.jsonl`（llm_call/tool_call/guard_deny 事件流）× `app.log`（loguru `[LLM]` 行 + `[request_id]` 贯穿）——三处交叉定位"哪次调用慢/贵/错"。设计出处 `docs/plans/tool-harness-upgrade.md:147-160`。


---

# 附录 C：RiffCode 异常降级、错误熔断与可靠性 — 实现梳理笔记

> 证据口径：`文件:行号` 均为当前工作区实测（含未提交改动）；不可复现的结论标『未验证』。
> 项目根：`/Users/darrenqi/程序/AiAgent/AiAgent_backend_langgraph`

---

## 1. 降级点清单（非关键路径失败只降级、不阻塞）

### 1.1 main_graph.py 内显式降级（每条均为 try/except → log + 继续）

| # | 降级点 | 落点 | 失败后行为 |
|---|---|---|---|
| 1 | ContextManager 初始化 | main_graph.py:882-897 | `self._ctx_mgr = None`，本 turn 无上下文管理照跑 |
| 2 | ContextManager on_step_start 前钩子 | main_graph.py:1768-1781 | 「on_step_start 失败（不阻塞）」 |
| 3 | ContextManager on_turn_end 后钩子 | main_graph.py:1176-1187 | 「on_turn_end 失败（不阻塞）」 |
| 4 | usage 计费追踪（usage scope 初始化） | main_graph.py:848-854 | 「追踪失败不阻塞执行」，降级无累计 |
| 5 | run 日志打点（trace configure_run_log） | main_graph.py:857-861 | 「打点降级不阻塞」，不落盘照常执行 |
| 6 | 用户 API key 装载 | main_graph.py:866-870 | 「降级系统 key」；user_api_key.py:88-90 网络异常返回 False 不抛 |
| 7 | 用量续读（会话 KV context_usage） | main_graph.py:908-928 | 「用量续读失败（降级 0）」，compress_count/floor/计费基数归零 |
| 8 | Planner 空待办 | main_graph.py:997-1002 | 「Planner 返回空待办列表，使用降级待办」→ 合成 1 条默认待办 |
| 9 | 断点保存（异常收尾路径） | main_graph.py:1160-1167 | note_failure+save_state 失败仅 WARNING，「失败断点保存失败(忽略)」 |
| 10 | pending_action 写前快照 save_state | main_graph.py:2696-2697 | 「失败只上报（on_checkpoint_error），不拦执行」 |
| 11 | 直答失败 | main_graph.py:1021-1027（新） | 「直答失败，降级统一执行」，不中断任务 |
| 12 | 收尾 project_tree 兜底推送 | main_graph.py:2836-2837 | 「兜底推送失败不影响任务完成」 |
| 13 | 内容回注（跳过语义） | main_graph.py:198 | 「回注失败不阻塞跳过语义（降级为旧文案）」 |
| 14 | 用量推送/持久化（turn 收尾） | main_graph.py:1223-1224 | 「用量推送/持久化失败（不阻塞）」 |

### 1.2 其他模块的同款降级

| # | 降级点 | 落点 | 失败后行为 |
|---|---|---|---|
| 15 | LLM 层打点（app.log + JSONL run 日志） | llm/factory.py:227-244 | 「打点永不阻塞」`except Exception: pass` |
| 16 | Planner LLM 规划失败 | graphs/nodes/planner.py:559-564 | 降级启发式规划 `_create_heuristic_plan` |
| 17 | plan_action_with_feedback LLM 失败 | planner.py:1014-1019 | 返回 `action=general_response` + 「降级执行（LLM 调用失败）」 |
| 18 | observe LLM 失败 | planner.py:1494-1500 | 同款 except → 降级结果 dict（不抛） |
| 19 | roundcap judge_continue LLM 失败 | roundcap_judge.py:27-29 | 「失败默认继续」返回 True |
| 20 | execution_journal 全部 DB 操作 | execution_journal.py:21-23, 410-412 | fail-open：「放行执行，无幂等保护」 |
| 21 | task_persistence 终态落库 | task_persistence.py:53-54 | fail-open，「写任务状态失败」仅 WARNING |
| 22 | sweep_orphan_tasks | db/session.py:199-202 | 「孤儿任务清扫失败（忽略）」不阻塞启动 |
| 23 | 多轮历史块读取 | api/v1/endpoints/agent.py:72-76 | 「历史缺失不影响执行」msgs=[] |
| 24 | ContextManager on_session_start（含 embedder） | main_graph.py:878-897 | 归入 #1 同一 try 块 |

### 1.3 关键路径 fail-fast（必须拦、立即终止）

- **输入安全检查**：main_graph.py:934-938、2734-2742 — `_guard.check_input` 不通过 → `state.error="安全检查失败"` → `_format_error` 终止。
- **ToolGuard 执行前拒绝**：guard.py:46-52（结构化 `_deny`）、182-257 — UNKNOWN_SKILL / MISSING_PARAM / INVALID_TYPE / PATH_ESCAPE / CONSECUTIVE_FAILURE / RISK_DENIED，不进 skill。
- **认证/授权失败**：api/deps.py:130-154、197 — `UnauthorizedException` / `InvalidTokenException` / `InsufficientPermissionsException` 直接抛（HTTP 层）。
- **预算耗尽**：llm/factory.py:176-179 — `check_budget` 不通过直接 `raise RuntimeError("预算不足…")`（`BUDGET_REJECT_ON_EXHAUSTED=true` 时）。
- **禁止假完成**：main_graph.py:1038-1043、1097-1130 — 待办失败/错误残留 → 发 `error` 不发 `complete`（轮次截断 `_rounds_capped` 除外）。
- 约定出处：docs/harness-engineering-interview.md §4.3（"安全守卫拒绝、认证失败必须立即终止"）。

---

## 2. 熔断体系三层

### 2.1 调用级：同 call_key ≥ 3

- main_graph.py:1601-1604：`tool_call_history` + `max_same_call = 3`。
- main_graph.py:1934-1944：`call_key = f"{action}:{json.dumps(params, sort_keys=True)}"`；`call_count >= 3` → `exit_reason="duplicate_call"` 中断本待办循环。
- main_graph.py:2399-2404：收尾文案「相同调用重复达到上限(3次)中断」。

### 2.2 工具级：连续失败熔断（guard.py，2026-12-09 半开冷却新契约）

- **计数与拒绝**：guard.py:223-245（begin §4）— `tool_consecutive_fail_limit`（config）达阈值 → `CONSECUTIVE_FAILURE` 拒绝下一次，提示「换一种达成方式」+ 冷却倒计时。
- **finish 计数**：guard.py:259-302 — ok 清零；失败累加，达阈值开拒绝窗（287-290）；用户取消不经此路。
- **分桶豁免（2026-12-09 生产复盘 session_1795066602864）**：guard.py:37-43、319-338 `_is_exempt_failure` — 不计数的失败：`error_code=AMBIGUOUS_SIDE_EFFECT`、config `tool_fail_exempt_codes`（如 MISSING_PARAM/INVALID_TYPE/PATH_ESCAPE）、detail 前缀 `exit_`（测试没过是业务结果）、含「文件不存在/任务目录外的脚本」（参数形态错）。
- **半开冷却**：guard.py:305-317 `_cooldown_deadline` — `tool_consecutive_fail_cooldown` 秒拒绝窗；冷却到期放行一次探测（begin §4 注释 244-245）：探测失败 finish 刷新窗口、成功清零——工具不再焊死到进程重启；`cooldown<=0` = 旧行为永久熔断直到成功一次。
- **测试**：tests/test_agent/test_breaker_half_open.py（146 行，8 用例）：test_exit_nonzero_not_counted:46、test_file_missing_detail_not_counted:57、test_exempt_codes_not_counted:66、test_operational_failure_still_trips_breaker:76、test_half_open_probe_after_cooldown:85、test_cooldown_zero_keeps_legacy_permanent:111、test_reset_clears_open_window:123、test_sandbox_exit_nonzero_stamped:132。

### 2.3 LLM / Provider 层

- **无 429/5xx 自动重试、无 fallback 模型**（实测证据）：`grep -n "retry\|fallback\|429\|5[0-9][0-9]" app/agent/llm/router.py app/agent/llm/providers/*.py` 无机制命中。router.py 只有 3 策略选型（cost/quality/balance，router.py:27-33）+ allowed/blocked 白名单。
- **超时**：factory.py:184-185 — 默认 120s（`getattr(request,'timeout',None) or 120.0`）；有 task_id 走 `cancellable_chat`（factory.py:249-255），配合 CancelSignal 可中断。
- **预算拦截（唯一的硬熔断）**：budget_manager.py:50-74 — 四态 NORMAL/WARNING/DEGRADED/EXHAUSTED（阈值 80%/95%/100%，env 可配）；factory.py:176-179 不足直接 raise；record_usage:76-79 累计；日/月自动重置 86-96。
- **降级在调用方**：planner 的 think/plan/observe LLM 异常全部降级（§1.2 #16-18）；用户 key 失败回落系统 key（router.py:43-50）。
- 结论：LLM 层"重试"实际由**外层执行循环**承担（correction 重规划带 last_error 重试原动作，docs/harness-engineering-interview.md §4.4），而非 HTTP 级 retry。

---

## 3. 防失控

### 3.1 LoopDetector（app/agent/state.py）

- 三类模式（state.py:142-271）：
  1. **精确循环**：同一计划重复 ≥3 次（`exact_loop_threshold=3`，state.py:150）→ `fallback_action="return_last_result"`（169-179）；
  2. **振荡**：计划两方案 ABAB/BABA 交替（`oscillation_threshold=2`，256-271）→ `fallback_action="merge_last_two_results"`（181-191）；
  3. **无进展**：连续结果完全相同 ≥3（`no_progress_threshold=3`）→ `fallback_action="summarize_partial_results"`（193-203）。
- `fallback_action` 字段定义：state.py:138（ObservationResult）。
- ⚠️ **未验证/疑似未接线**（当时状态；2026-12-19 Task 4 已接线 `detect()`，本条已过时）：`grep -rn "_loop_detector" app` 仅命中 main_graph.py:24（import）与 472（持有实例 `default_loop_detector`，state.py:352）；全仓未发现 `LoopDetector.detect()` 调用点，tests 无引用。即检测逻辑存在但当前主循环疑似未调用，docs 描述的行为与代码接线不一致——引用时需谨慎。

### 3.2 30 轮硬上限 + 末轮强制交付

- 30 轮：execution_state.py:119 — `max_iterations = int(os.getenv("AGENT_MAX_ROUNDS", "30"))`；`check_termination`「达到最大迭代次数」(292-293)；main_graph.py:431-435 `_stop_result` 标 `state.context["_rounds_capped"]=True`；循环入口兜底 main_graph.py:1324-1327（预算用尽不启动新待办）。
- 末轮强制交付：main_graph.py:1712-1726 — `loop_idx+1 >= _round_budget` 注入「【最后一轮·强制交付】禁止再收集信息、必须产出交付物」；`deliverable=answer` 时变体为「直接作答、禁止写任何文件」（1713-1719）。
- 截断续跑：roundcap_judge.py:10-12（HINT「已达30轮上限…请输入:继续执行」）、cap_notice:63-68 追加提示；cap_restore → `extend_budget`（execution_state.py:305-307，追加一个 `_round_window` 窗口）。

### 3.3 测试失败数下降追加轮次预算

- `_extract_fail_count`：main_graph.py:116-135 — 解析 pytest（`N failed`/`N errors`）与 unittest 摘要，errors 并入失败数。
- 消费点：main_graph.py:2163-2179 — `_fails_now < _prev_fail_count`（失败数下降=实质进展）→ `_round_budget = min(_round_budget + 2, 16)`。
- 同口径其他追加：缺失清单缩短 +2（2124-2128）、成功落盘新文件 +2（2131-2162，op 白名单含 delete）、另有 +1 退款机制上限 19（2185、2195）。
- 轮次预算基线：默认 5 轮（main_graph.py:1609-1613，`_round_budget = max_loop_iterations`，注释：默认5轮、上限16）。

### 3.4 重复调用上限

- 同 call_key ≥3 中断（见 §2.1）；另有咨询类任务拦截写文件 ≤3 次强制 `file_blocked` 完成（main_graph.py:1876-1917、2385-2397，新）——保证"循环必有出口"。
- 坏计划拦截前移：planner `_refresh_params_invalid`（planner.py:1022-1033）→ `params_invalid` 为真不进执行直接 correction（main_graph.py:1917-1919 `build_plan_interception`，函数定义 :32）。

---

## 4. 断点与恢复

### 4.1 写操作幂等 execution_journal（app/agent/execution_journal.py）

- **机制**：执行前写 intent（status=running）→ 执行后回写 done/failed；崩溃残留 running 行，重入裁决（文件头 9-14）。
- **语义三值**（SKILL.md frontmatter `op_semantics`，resolve_semantics:86-113）：`idempotent`（读/整文件覆盖写，不记 journal 零开销）/ `conditional`（move/delete/edit，世界状态核验）/ `once`（exec/network/未声明，默认——宁可重规划不重复副作用）。
- **裁决树 open_journal**（306-412）：
  - EXECUTE（放行）/ REPLAY（复用上次结果快照）/ AMBIGUOUS（返回 `AMBIGUOUS_SIDE_EFFECT` 让模型先核验）——常量 57-60；
  - conditional：核验通过 → REPLAY（`verify_applied`，339-360，无快照也合成 verified_replay）；核验否定 → EXECUTE（`verify_not_applied`）；核验不了按状态退化（366-383）；
  - once：`done` 且 `DONE_FRESH_SECONDS=120`（行 50）内 → REPLAY（386-392）；`failed` → EXECUTE（`retry_after_failed`）；老 `done` → EXECUTE（`stale_done`）；`ambiguous` 且模型仍原样重发 = 知情决定 → EXECUTE（`adjudicated_retry`，401-407）；
  - fail-open：任何 DB 异常 → EXECUTE（410-412）。
- **清理**：STALE_DAYS=7 时间兜底 + 每小时 purge（53-55、325）。

### 4.2 PostgresSaver checkpoint

- ExecutionStateManager 断点经 `PostgresSaver.save_working/get_working/delete_working` 落库（execution_state.py:318-330 `_get_pg_saver` 延迟获取，失败返回 None 走降级；pgsaver.py:254/341/370）；`save_state` 序列化 scratchpad/todos/errors/failed_error/pending_action/version（execution_state.py:347-367）。

### 4.3 note_failure 断点续跑

- `note_failure`（execution_state.py:482-491）：失败收尾不抹待办，`failed_error` + scratchpad 记「任务失败收尾」。
- 调用点：main_graph.py:1053-1055、1119-1121、1162-1167（三处收尾，均先落库再发终态事件）。
- 续跑判定 `judge_continue`（roundcap_judge.py:14-29）：LLM 判用户新消息是否"继续执行"，失败默认 True；`cap_restore`（31-61）：capped→`extend_budget`；failed→`prepare_resume`；failed 且全部待办已完成→丢弃断点（44-48）。
- `prepare_resume`（execution_state.py:492-508）：FAILED/IN_PROGRESS 待办回 PENDING，消费 pending_action 快照写「【断点】上次中断时正在执行: X」。

### 4.4 version 乐观锁

- execution_state.py:139-146：`_version` 基线 + `save_failures/last_save_error` + `on_checkpoint_error` 回调（reason: `save_failed | version_conflict`，152-156）。
- save_state（347-371）：写 `version+1`，`expected_version=self._version` CAS；冲突=同会话并发覆盖 → 采纳库里较新 base 重试一次，仍失败才上报（不再静默丢断点）。SSE 挂接：main_graph.py:545 `self._state_manager.on_checkpoint_error = self._report_checkpoint_error`。

### 4.5 pending_action 写前快照

- execution_state.py:132-134、510-529（begin/end）；派发点 main_graph.py:2696-2732 — 执行前 `begin_pending_action` + `save_state()` 落库，`finally end_pending_action()`。
- 只存 action + params sha256 前 8 位（docs/plans/current-sprint.md §H P1），进程被杀时库里留"卡在哪一步"。

### 4.6 task_persistence 终态落库 + sweep_orphan_tasks

- task_persistence.py:27-54：状态同步写 tasks 表（只 UPDATE 不 INSERT；completed 不被取消/断连覆盖；全程 fail-open）；schedule_task_status fire-and-forget（57-73，无事件循环跳过交给 sweep 兜底）。
- sweep_orphan_tasks（db/session.py:168-202）：启动时把 running/pending 超 2 小时的孤儿任务置 failed（"服务重启/崩溃中断"）；清扫失败不阻塞启动。

### 4.7 取消信号 cancel_signal

- cancel_signal.py:15-61：`CancelSignalManager` 单例（register/unregister/cancel/is_cancelled，asyncio.Lock 保护）；factory.py:249-255 `cancellable_chat` 在 LLM 调用期响应取消；main_graph 每次 LLM 调用后 `_check_cancelled()`（如 1786-1787、1036-1038），返回 `_format_cancelled_result`。

---

## 5. 未提交 main_graph.py +505 行改动（`git diff app/agent/graphs/main_graph.py`，diff 实测 689 行）

> git status 同批未提交：guard.py（半开熔断）、planner/integrator/intent_detector、4 个新测试。以下括号内为当前文件行号。

1. **`_fast_observe` observe 快路径**（def main_graph.py:301，diff +15-95）：写类动作（file_operations write/create/edit、code_generator、add_files_to_project、improve_file）成功、输出 ≤ `observe_fast_max_chars`、承诺产出可磁盘判定时，确定性直填观察结果，**省一次 LLM observe**（生产 57 步取证 46/57 步是 LLM 调用）；被系统跳过的读直接判达成；读类/超长/无产出声明返回 None 走 LLM observe 兜底。消费点 main_graph.py:2072。测试 test_observe_fast_path.py。
2. **direct_answer 简单问答直答**（main_graph.py:1013-1033 + `_finish_direct_answer` def 2848，diff +113-140、+639-685）：planner 初判 [CHAT] 单待办（chat=True）且任务文本未点名文件（`_seed_files_from_task_text`）→ `Planner.direct_answer`（planner.py:668）一次 LLM 直答，不进 Thought-Planning 循环；失败降级统一执行引擎（1021-1027）；收尾遵守"先落库（断点清理/任务完成）再发 complete"铁律。测试 test_direct_answer.py。
3. **think_plan_merged 思考+规划合并**（main_graph.py:1787，diff +266-320）：原 think→plan 两次 LLM 调用（生产取证 45 次调用里各 16 次）合并为一次 `plan_action_with_feedback`，thought 从 `plan_result.pop("thought")` 回填；LLM 失败降级路径不变。测试 test_think_plan_merged.py。
4. **带缺口交付降级**（main_graph.py:1102-1110，diff +183-198）：待办有缺口（state.error）但综述 ≥200 字已实质生成 → 记 `_gap_note`、`state.error=None`，降级"带缺口完成"不报错（2026-12-12 e2e：东材科技查不到仍被误判失败）。
5. **咨询类禁写文件**（main_graph.py:1878-1917、2385-2397，diff +338-377、+534-547）：`deliverable=answer` 时写文件族计划拦截走"天然跳过"引导观察（不打回防死循环，`_file_block_count += 1` :1885），第 3 次强制 `exit_reason="file_blocked"` 按已完成收尾（:1898）——循环必有出口。
6. **merged_params 防参数污染**（diff +386-395、+325-330）：不再把执行 params 写回 `todo_item.params`（会泄漏进下一轮 search 调用，2026-12-12 ToolGuard 取证）；仅 general_response 合并待办声明参数。
7. **`_push_final_project_tree` 收尾全量推文件树**（def main_graph.py:2804，diff +595-637）：sandbox 跑脚本落盘的产物（docx 等）不走 file_operations，前端结构区看不到；收尾兜底推一次全量树，且必须推在 complete 之前（complete 会让前端断开）。
8. **网页检索来源**：`_web_sources` 收集（main_graph.py:1981 附近，diff +403-417，去重上限 10）→ final_summary 带 sources 角标（1071）；观察事件带 `web_count`（diff +503-519）。
9. **读回跳过内容回注**（diff +555-590）：read_after_write 跳过分支补 P0 同款磁盘回注（`_read_files_snapshot` → data.content），防"内容还在上下文"被折叠证伪后断粮重试读。
10. **`_search_history` 观察历史累计**（diff +231、+459-476）：防观察只看本轮结果把"历史已覆盖"误判为未完成。
11. **deliverable=answer 豁免承诺文件补齐**（diff +219-223）：问答/检索类不强制补 .md 占位文件（防兜底循环写垃圾文件）；末轮提示同步变体（diff +249-255）。
12. **综述覆盖中间态 final**（diff +149-172）：generate_completion_summary 成功且 ≥200 字时覆盖 integrate 的 final 消息，防 `execute().result` 拿到 "None"；`todos: list = []` 防 unbound（diff +105）。

### 附：新测试（git status untracked）

- tests/test_agent/test_breaker_half_open.py（熔断分桶+半开冷却，8 用例）
- tests/test_agent/test_direct_answer.py（直答路由契约 4 条）
- tests/test_agent/test_observe_fast_path.py（快路径契约 3 条）
- tests/test_agent/test_think_plan_merged.py（合并调用契约 3 条）

---

## 可复现验证命令

```bash
cd /Users/darrenqi/程序/AiAgent/AiAgent_backend_langgraph
git diff app/agent/graphs/main_graph.py | wc -l            # 689 diff 行
grep -rn "_loop_detector" app --include=*.py               # LoopDetector 接线核查（仅 import+持有）
grep -n "retry\|fallback\|429" app/agent/llm/router.py app/agent/llm/providers/*.py  # 无 LLM 层重试
grep -n "AGENT_MAX_ROUNDS" app/agent/execution_state.py    # 30 轮上限（:119）
pytest tests/test_agent/test_breaker_half_open.py -q        # 半开熔断契约
```


---

# 附录 D：RiffCode（AiAgent_backend_langgraph）RAG / 知识与记忆 实现梳理

> 梳理日期：2026-12-17。每条给 `文件:行号` 或可复现 grep 证据；不确定处标『未验证』。
> 范围：`app/agent/experience/`、`app/agent/memory/`、`app/agent/context/`（recall/embedding 部分）、全库检索能力盘点、断点恢复记忆回注。

---

## 0. 总览（TL;DR）

| 子系统 | 现状一句话 | 生产是否接线 |
|---|---|---|
| experience/ 经验库四件套 | 全内存实现；"向量检索"实为 LLM 打分；`experiences` 表存在但**无 embedding 列** | **否**——planner 里 import 被注释、返回 None（`planner.py:1678-1685`） |
| memory/ 三层记忆 | 4 张 PG 表 + 内存镜像；实际只用 conversation_messages（写+读）与 working_memory（断点） | 半接线——`initialize()/load_from_db()/save_all_to_db()` 全库无调用方 |
| context/recall.py 分层召回 | trigger 快层（生产默认无触发词）→ 向量阈值层（内存余弦）→ LLM 层（只有占位，无实现） | 是——随 ContextManager 每 turn 生效，但**turn 内**生效 |
| context/embedding.py | 智谱 embedding-3 同步客户端，2048 维 | 是——`main_graph.py:884-890`；无 key 时优雅跳过向量层 |
| 独立知识库/RAG 问答 | **不存在**。检索=search（联网）+ search_files（目录 grep）+ experience（未接线）+ context recall（会话内） | — |
| pgvector | 仅依赖声明（`pyproject.toml:53-54`），全库无 Vector 列/无 pgvector 迁移 | 二期规划，未落地（与 README_CONTEXT.md:80 说法一致） |

---

## 1. experience/ 经验库四件套

### 1.1 base.py — 数据结构与存储接口
- `Experience` dataclass（`base.py:11-23`）：id、task、task_type、description、solution、steps(list[dict])、success、created_at、success_count、metadata。
- `BaseExperienceStore` ABC（`base.py:26-57`）：save / get / search(query, task_type, top_k) / delete / increment_success。
- **唯一实现是内存版** `MemoryExperienceStore`（`saver.py:184-242`）；全库 grep `BaseExperienceStore` 仅命中 base.py:26、saver.py:20/184、retriever.py:20——**没有 DB/向量库实现**。

### 1.2 saver.py — 保存侧
- `ExperienceSaver.save()`（`saver.py:24-87`）：**只存成功经验**，失败直接跳过（`saver.py:49-51`）。生成 md5 截断 16 位 id（`saver.py:127-131`）；无 store 时进内存 `_pending_queue`（`saver.py:79-83`）。
- `MemoryExperienceStore.search()`（`saver.py:201-225`）：**纯小写子串匹配**（query in task/description/solution，`saver.py:213-218`），按 (success_count, created_at) 降序，取 top_k。注释自述"生产环境应使用数据库或向量数据库"（`saver.py:186-189`）。

### 1.3 retriever.py — 检索侧（关键：无真向量）
- `retrieve(strategy=vector|keyword|hybrid|all)`（`retriever.py:30-63`），默认 hybrid。
- **"向量检索"不是向量检索**：docstring 自述"当前实现使用 LLM 生成伪嵌入进行匹配"（`retriever.py:73-75`）。流程：LLM 提任务特征（`retriever.py:165-182`）→ 对最多 50 条经验逐条 **LLM 打 0-1 相似度分**（`retriever.py:184-213`，prompt 要求"只返回一个数字"）→ >0.5 入选（`retriever.py:91`）。解析失败回退词重叠（`retriever.py:208-210`）。每条经验一次 LLM 调用，成本高。
- **关键词检索**："基于 BM25 的简化实现"实为**词集合重叠率** = |A∩B| / max(|A|,|B|)（`retriever.py:111-135`，打分在 117-124）。
- **混合**：RRF 融合，k=60，向量路权重 0.6、关键词路 0.4（`retriever.py:137-163`）。
- `get_relevant_plan()`（`retriever.py:252-274`）：把经验 steps 包装成 `source=experience` 的计划供 Planner 参考（**无调用方**，见 1.5）。

### 1.4 reranker.py — 打分逻辑
- `rerank()`（`reranker.py:21-45`）：对每条经验算综合分后降序。
- 打分公式（`reranker.py:47-65`）：
  `score = min(1.0, 0.5 + min(success_count*0.1, 0.5) + recency_boost + type_match_boost)`
  - recency_boost（`reranker.py:67-78`）：≤7 天 +0.2；≤30 天 +0.1；≤90 天 0；>90 天 **-0.1**。
  - type_match_boost：context.task_type == exp.task_type 时 +0.2（`reranker.py:60-62`）。
  - 注意：**不接收检索相似度**，query 参数实际未参与打分（`reranker.py:47-65` 只用 exp/context）。
- `filter_by_threshold(threshold=0.3)`（`reranker.py:80-86`）：名为"过滤低分经验"，实际比较的是 `exp.success_count >= threshold`（次数而非分数）——疑似语义 bug，标注：**静态判定，未跑测验证**。

### 1.5 存什么表 & embedding 列现状（文档"二期 pgvector"核验）
- 表 `experiences`（`app/models/experience.py:26-129`，`__tablename__` 在 :52）：
  task(String500, idx)、task_type(String50, idx)、description(Text)、solution(Text)、steps(JSON)、success(Boolean)、success_count(Int)、failure_count(Int)、meta_data(JSON)、user_id(FK users) + IDMixin/TimestampMixin。
- **无 embedding 列**——模型字段清单（`experience.py:55-129`）与建表迁移（`alembic/versions/001_initial.py:32-47`）均无任何向量列；后续迁移 grep `alembic/` 里 `embedding|vector` 仅命中 007 的 experiences 默认值修复，无 pgvector 迁移。
- 结论：**文档说法属实**。README_CONTEXT.md:80"experience 表无 embedding 列，二期加 pgvector 迁移"、docs/context-management-code-map.md:195 同。但 `app/models/experience.py:47` 的类 docstring 写"向量相似度检索 (pgvector)"是**规划描述，与实现不符**。
- `pyproject.toml:53-54` 已声明 `pgvector>=0.2.0` 依赖，但全库 grep `pgvector|Vector(` 无任何代码使用（仅文档/依赖/注释命中）。

### 1.6 接线现状（重要）
- **未接入执行流**：`planner.py:1678-1685` `_retrieve_similar_experiences()` 标注"预留接口"，ExperienceRetriever 的 import 与调用**被注释**，函数 `return None`。
- ExperienceSaver / ExperienceReranker 全库无调用方（grep `ExperienceSaver|ExperienceReranker` 仅命中类定义文件）。
- 无 `tests/test_experience*`（grep 无命中）。
- 结论（当时）：experience 四件套是**框架代码/死代码**，`experiences` 表在生产中没有写入方（除非手工灌数）——2026-12-19 起检索已接线（B3-P0），本条部分失效。

---

## 2. memory/ 三层记忆

### 2.1 short_term.py
- `ConversationBuffer`（`short_term.py:9-59`）：最近 N 条消息（默认 50，:14），`add_message` 同步进内存 + await `db_saver.save_message`（:43-49，注释明言不再 fire-and-forget）。
- `WorkingMemory`（`short_term.py:62-115`）：key-value，最多 10 项（:66），写入同步 `db_saver.save_working`（:87-92），删除为软删 `delete_working`（:103-107）。
- `ShortTermMemory`（:118-188）聚合两者；`load_from_db()`（:170-188）从 `get_recent_messages` / `get_all_working` 回填内存。

### 2.2 long_term.py
- `SemanticMemory`（`long_term.py:9-64`）：事实 dict；`search()` 是**小写子串匹配**（:55-64）；写入走 `db_saver.save_fact`（upsert）。
- `EpisodicMemory`（:67-124）：事件列表，默认上限 100（:71），FIFO 淘汰（:93-94）；写入 `db_saver.save_episode`。
- `LongTermMemory`（:127-185）聚合；`load_from_db()`（:170-185）回填。

### 2.3 manager.py — MemoryManager
- 构造：`PostgresSaver(db_session)`（有 db 才持久化，`manager.py:21`）+ short/long_term。
- API：add_user/assistant/system_message、get_conversation_history、save_episode、remember_fact、recall_fact、search_memory（只查 semantic）、get_context_for_llm（:81-84，取最近 20 条转 role/content）、save_all_to_db（:86-101，四类记忆打包 `save_session_context`）、initialize/load_from_db（:32-35, 103-105）。
- **调用面核查（grep `MemoryManager\(|\.initialize\(\)|load_from_db|save_all_to_db|get_context_for_llm|\.save_episode\(|\.remember_fact\(|\.recall_fact\(|\.search_memory\(`）**：
  - 只有 `agent.py:181-184, 314-320`（add_user_message/add_assistant_message）与 `websocket.py:24, 72-85`（同上）在用；
  - `initialize()/load_from_db()/save_all_to_db()` **无任何调用方**（仅 manager.py 内部定义/互调）→ 记忆写库后**不会回填内存**，`get_context_for_llm` 也无人调用；
  - `save_episode/remember_fact/recall_fact/search_memory/add_system_message` **无调用方** → semantic_facts/episodic_events 两表在生产流里**只写不读、甚至无写入方**（静态判定）；
  - `websocket.py:24` 构造 MemoryManager **不传 db** → ws 链路里 memory 是纯内存的（静态判定）。

### 2.4 pgsaver.py + models.py — 4 张表
| 表 | 模型（memory/models.py） | 要点 |
|---|---|---|
| `conversation_messages` | `ConversationMessage`（models.py:24-77，表名 :44） | session_id/role/content/metadata(JSONB，映射名 message_metadata→列 "metadata"，pgsaver.py:62-64 注释记录过遮蔽坑)/sequence |
| `semantic_facts` | `SemanticFact`（:80-124，表名 :102） | (session_id, fact_key) 唯一索引（:122），fact_value JSONB |
| `episodic_events` | `EpisodicEvent`（:127-179，表名 :151） | episode_id 唯一（:162），event_data JSONB + summary |
| `working_memory` | `WorkingMemory`（:182-231，表名 :209） | (session_id, memory_key) 唯一（:229），**软删除** SoftDeleteMixin |

- `PostgresSaver`（pgsaver.py:28-444）：消息顺序号自增（:50-56）；fact/working 均 PostgreSQL upsert（:128-141, :276-292）；`save_working` 支持**乐观锁 CAS**（expected_version，:294-339：版本不符不写、只在软删行复活）；working 删除=软删（:370-381）；`save_session_context/load_session_context` 批量四类记忆（:396-444）。

### 2.5 与 context/ 的交汇点
1. **history_note 进 prompt（真交汇，生产在用）**：`conversation_messages` → `_load_hist_note`/`_history_note`（`agent.py:69-90` 非流式；`agent.py:389+` 流式，均 PostgresSaver.get_messages 取近 6 条、去重本轮任务、截 300 字）→ `state.context["history_note"]`（`agent.py:217, 431`）→ 并入 thought_context（`main_graph.py:1640-1642`）与 direct_answer（`main_graph.py:1022-1025`）。与 docs/context-management-code-map.md:190"交汇点 ①"一致。
2. **PgSaverStore ← PostgresSaver（文档交汇点 ②，但未接线）**：`context/store.py:43-80` PgSaverStore 用 PostgresSaver 存卸载原文（ref 形如 `pgsaver://<sid>/<seq>`）。但：(a) 全库无 `PgSaverStore(` 实例化/`register_store("pgsaver")` 调用（grep 证据），`get_store` 只注册 memory（store.py:86-93）；(b) **API 不匹配**：`put()` 传 `value=` 关键字（store.py:59-64）而 `PostgresSaver.save_working` 形参是 `memory_value`（pgsaver.py:254-259），`get_working_sync` 在 PostgresSaver 上**不存在**（pgsaver.py 全文只有 async get_working:341）→ 该类当前**跑不通**（静态判定，未运行验证）。
3. **断点状态复用 working_memory 表**：ExecutionStateManager 的 `execution_state` 就存 working_memory（见 §5）——memory 的表被 context/断点体系当作持久层用。
4. session_contexts KV（`app/models/experience.py:330-389` 的 SessionContext + `tools/session_context.py`）被 ContextManager 用量续读用（`main_graph.py:908-928`，context_usage 键）——属于任务上下文 KV，不算记忆三层，但同为"记忆类"持久层。

---

## 3. context/recall.py 分层召回 与 embedding.py

### 3.1 RecallEngine（recall.py:30-145）
- 头注释（recall.py:1-5）：trigger 快层 → 向量阈值层 → (可选 LLM 层，默认关)；embedding **在卸载时算好**（每项一次），回忆侧只做内存余弦+阈值，零网络/零 LLM。
- 分层流程（`recall()`，recall.py:62-145）：
  1. **触发词快层**（:71-91）：`cfg.trigger_map` 词命中 query → 对应项直接置 LOADED（JIT 加载全文）并**返回**（不再走向量，:89-91）。注意：`trigger_map` 默认空 dict（`context/config.py:51`），全库仅测试设置过（tests/test_context/test_context_manager.py:207）→ **生产默认触发词层实际不命中任何东西**（静态判定）。
  2. `trigger_only` 短路（:93-96）。
  3. **向量阈值层**（:98-145）：先筛候选（未加载、非 SYSTEM_PROMPT/CONSTRAINT、已有向量，:105-108）→ 无候选直接跳过（:109-111，省 query embedding）→ 才调 `embed_fn(query)`（:113-122，失败/为空均优雅跳过）→ 内存余弦（`_similarity`，:53-58，用 scoring.cosine）→ 最高相似度 < `similarity_threshold`（默认 0.5，config.py:15）跳过（:130-134）；命中按 top_k（默认 5）JIT 加载（:136-145）。
- **LLM 层：只有接口占位**。`RecallConfig.llm_judge: bool = False`（config.py:17-18）；`llm_judge_fn` 仅存入 self（recall.py:35, 40），`recall()` 全程**未调用**（grep `llm_judge` 全库仅 config.py:18 + recall.py:35,40）→ "默认关"实为"未实现"（静态判定）。
- 向量登记：`store_embedding/has_embedding`（:46-51），由 manager 卸载时补算（`manager.py:147-150`；测试 tests/test_context/test_embedding.py:120-186 覆盖"卸载补算/失败跳过/向量层关不烧调用"）。
- **生命周期边界**：ContextManager 在 `execute()` 每次调用新建（`main_graph.py:880-897`），`RecallEngine._vectors` 是实例内存（recall.py:42）→ 向量索引/召回**只在单 turn 内跨 step 生效**，不跨 turn 持久（config.py:10 注释写"跨轮/跨项召回"，与实现生命周期不符；无落库点）。跨 turn 持久的只有 `context_usage` 计数（main_graph.py:908-928）。

### 3.2 ZhipuEmbedder（embedding.py）
- 移植自 Agentic Library（embedding.py:1-13 头注释）：智谱 `embedding-3`、**2048 维**、批量 64、429/5xx 重试（max_retries=3 线性退避）、响应按 index 排序 + 维度校验（:95-131）。
- 同步 httpx（阻塞在卸载钩子，每批一次 HTTP）；async 化=二期（:5-8）。
- Key：`ZHIPU_API_KEY`；base_url 可用 `ZHIPU_EMBED_BASE_URL` 覆盖（:49-52）。无 key 时 `embed()` 抛 `EmbeddingError`、`embed_one()` 返回 None（向量层优雅跳过，:10-12, 75-83）。
- 接线：`main_graph.py:884-890` —— `embed_fn=_embedder.embed_one if _embedder.api_key else None`，ContextManager 初始化失败仅降级不阻塞（:895-897）。
- 明确**不移植** pgvector 的随机投影降维（embedding.py:7-8）——一期会话内全量 2048 维余弦。

---

## 4. 全库检索能力盘点（knowledge / retriev / vector / pgvector / embedding 关键词核查）

**结论：没有独立知识库/文档 RAG 问答。**"检索"能力 = 以下 4+1 项：

1. **skills/search（联网搜索）**：`app/agent/skills/search/`。多路改写（时间锚点/主题拆分/维度补充）+ 热榜匹配 + 并发检索 + LLM 筛噪（SKILL.md:3）。联网失败兜底 `_search_llm` 是 **LLM 凭参数化知识作答**（skill.py:405-407 prompt"请根据你的知识库"——指模型自身知识，返回 `data.source=llm`），**不是向量知识库**。
2. **skills/search_files（目录检索）**：`app/agent/skills/search_files/`。任务目录内正则/glob（文件:行号:匹配行），纯文件扫描，无索引（SKILL.md:1-2）。
3. **experience 检索**：代码在（retriever.py）但**未接线**（见 §1.6）——2026-12-19 B3-P0 已接线。
4. **context recall**：会话内上下文项召回（见 §3），不是知识库。
5. （旁支）`ItemType.KNOWLEDGE = "knowledge"`（context/items.py:17）只是上下文项分类枚举；tests/test_context/test_embedding.py:151 用它注册上下文项做召回测试。不构成知识库功能。

**关键词核查记录**：
- `knowledge|知识库|KnowledgeBase`：命中 = README/docs 规划文字、search skill 的 LLM 兜底 prompt、ItemType 枚举、测试内容——**无知识库模块**。
- `pgvector|Vector(|vector_store`：命中 = pyproject.toml:53-54（依赖）、docs/README 规划、models/experience.py:47（docstring）、embedding.py:7（注释）——**无代码使用**。
- `embedding|Embedder|embed_fn`：命中 = context/embedding.py、context/manager.py、recall.py、scoring.py、main_graph.py:884-889、tests/test_context/*——**全部属于 context 会话内向量召回**，experience 表无 embedding。
- `retriev|检索`：命中 = experience/retriever.py（2026-12-19 已接线）+ main_graph 的"问答/检索类任务"业务话术 + intent_detector 的 search 意图——无其他检索器。

---

## 5. 断点恢复时记忆如何回注

断点 = `ExecutionStateManager` 状态，落在 **working_memory 表**（key=`execution_state`，`execution_state.py:106`）。

### 5.1 落盘内容（save_state，execution_state.py:329-408）
state_data = scratchpad + user_input + todos(全量 TodoItem.to_dict) + current_todo_index + iteration + errors + failed_error + pending_action（"卡在哪一步"写前快照）+ version + saved_at（:350-361）。经 `PostgresSaver.save_working` **乐观锁 CAS** 写入（:362-367）；冲突时采纳库内新版本重试一次，仍失败→`on_checkpoint_error` 上报 SSE（:368-395；main_graph.py:544-566 接上报通道）。

### 5.2 回注流程（下一次 execute）
1. `load_state()`（execution_state.py:410-463）：恢复 todos/scratchpad/current_todo_index/iteration/errors/failed_error/pending_action/_version。
2. `main_graph.py:953-980`：`restored and todos` → `state.context["_todos"]` 同步断点待办（:968-969，终稿总结/前端同步依赖）→ `on_step("resumed")` + `on_step("todos")`（:970-975）。不恢复则走新规划（:981-996）。
3. **续/弃判定** `cap_restore`（roundcap_judge.py:31-61）：截断（iteration≥max）或失败收尾（failed_error 非空）时，用 **scratchpad 前 500 字作 prior** 调 LLM judge 判"继续还是新任务"（:49-52, judge prompt :20-22）；继续→`extend_budget()`+`prepare_resume()`（FAILED/IN_PROGRESS 待办复位 PENDING=恢复即重试，execution_state.py:492-499）；新任务→丢断点返回 None（:60-61）。失败但待办全完成=无可续断点，直接丢（:44-48）。
4. **对话记忆回注（另一条线）**：每请求由 `_load_hist_note`/`_history_note` 从 `conversation_messages` 读最近 6 条（去重本轮任务、每条截 300 字）→ `state.context["history_note"]` → 并入 thought_context（main_graph.py:1640-1642）与 direct_answer（:1022-1025）。这是**唯一真正回注进 LLM prompt 的长期记忆**。
5. **上下文用量续读**：`session_contexts["context_usage"]` 从 KV 续读 compress_count/used floor/billed_* 累计（main_graph.py:908-928，cc_ver 版本兼容逻辑 :916-926）。

### 5.3 边界/注意
- **scratchpad 不进 prompt**：恢复后 scratchpad 仅供 cap_restore judge 与记录；全 app grep `.scratchpad` 读取点仅 roundcap_judge.py:49（其余全是 execution_state.py 内部追加/持久化、main_graph.py:1807/2023 追加）。→ 恢复轮 LLM 看不到完整执行历史，只有 todos+history_note（静态判定）。
- MemoryManager 的 initialize/load_from_db 无调用方（§2.3）→ 断点恢复**不经过** MemoryManager；回注链路 = ExecutionStateManager（工作记忆/断点）+ history_note（对话）+ context_usage（用量）。
- `pending_action`（execution_state.py:132-134, 449-451）恢复后可知道"卡在哪一步"；`prepare_resume` 尾部继续消费它（execution_state.py:500-506，截断处未读完，行为细节『未验证』）。
- 顺序铁律（main_graph.py:1128-1130 注释、2857-2880 直答收尾）：**先落库（断点/任务状态）再发终态事件**，防前端断连丢断点。
- execution_journal.py:5 提到"执行断点是事后落盘的（每步执行完才 save_state）"——写操作中途崩溃的窗口存在（『未验证』是否已由 journal 补偿）。

---

## 附：证据速查 grep 命令

```bash
# experience 无接线
grep -rn "ExperienceRetriever\|ExperienceSaver\|ExperienceReranker" app/
# → 仅类定义 + planner.py:1681-1682 注释行

# 无 embedding 列/pgvector 代码
grep -rn "pgvector\|Vector(" app/ alembic/ | grep -v __pycache__
grep -n "embedding" app/models/experience.py alembic/versions/*.py
# → 无命中（列级）

# MemoryManager 回注 API 无调用方
grep -rn "\.initialize()\|load_from_db\|save_all_to_db\|get_context_for_llm" app/
# → 仅 memory/ 内部定义

# LLM 召回层未实现
grep -rn "llm_judge" app/
# → 仅 config.py:18 + recall.py:35,40

# trigger_map 生产为空
grep -rn "trigger_map" app/ tests/ | grep -v __pycache__
# → config.py:51（默认空）、recall.py:73、仅测试设置
```


---

# 附录 E：RiffCode（AiAgent_backend_langgraph）Agent 编排与故障排查 — 实现细节笔记

> 证据口径：`文件:行号` 均为本次实测 grep/read 所得（工作区含未提交改动，与 git HEAD 有差异，见 §1.5）。
> 不确定处标 『未验证』。整理时间：2026-12-17，git HEAD = a487b01。

---

## 1. 编排（AgentGraph 主循环 + 六节点 + 三个备用图）

### 1.1 `AgentGraph.execute` 主循环（app/agent/graphs/main_graph.py，共 2957 行）

**execute() = 791–1225（一次 turn = 一个用户请求）**，命令式循环而非声明式 DAG（docs/architecture/overview.md §6.2 自述）。主干顺序（行号为实测）：

| 步骤 | 行号 | 内容 |
|---|---|---|
| 0 | 814–870 | `task_manager.create_task`（814）；重置读回守卫（830）；给 planner/intent_detector/integrator 设 task_id 支持取消（841–843）；LLM 用量 scope 重置（848–854）；`configure_run_log` 开启本 turn JSONL（856–861）；用户级 DeepSeek key 装载（866–870，失败回落系统 key） |
| 1 | 876 | `on_step("planning", {"status": "开始执行任务"})` |
| 2 | 880–928 | ContextManager 初始化（失败降级 None 不阻塞，895–897）；会话 KV 续读 billed_* / context 用量（908–928） |
| 3 | 932–941 | `_check_cancelled`（932）→ `_safety_check`（934）→ `_detect_intent`（941） |
| 4 | 945–961 | `_create_execution_context`（945，max_iterations=15/parallel/max_retries=3/step timeout 300–600s，1249–1257）；`_ensure_state_manager`（951）；断点恢复 `load_state` + `cap_restore`（955–961，30 轮截断续跑判断） |
| 5 | 963–1004 | 恢复分支：`resumed`+`todos` 事件（971–975）；新任务：`planner.create_quick_todos`（983）→ `todos` 事件（993）；空清单降级默认待办（1000–1004） |
| 6.0 | 1006–1033 | **direct_answer 快路径（未提交）**：单条 `chat=True` 待办 + 任务文本无点名文件（`_seed_files_from_task_text`，1018）→ `planner.direct_answer`（1022）→ `_finish_direct_answer`（1032/2848）；失败降级统一引擎（1027–1028） |
| 6 | 1036 | `_execute_unified(state, exec_context, on_step)`（1260–1533） |
| 7 | 1039–1044 | 待办有失败 → `state.error="N/M 个待办失败：任务未按要求完成"`（2026-11-09 规则：没做完禁止标完成） |
| 8 | 1047–1058 | **Supervisor 终检**：`self._supervisor.evaluate`（1047）reject → **先落库** `note_failure+save_state`（1053–1055）再 `error` 事件（1057） |
| 9 | 1061–1094 | `_integrate_results`（1061）→ `generate_completion_summary`（1067）→ `final_summary` 事件（1088，含 suggestions/sources）；综述 ≥200 字覆盖 final 消息（1078–1086） |
| 10 | 1101–1126 | 带缺口降级：综述已实质交付则 `_gap_note` 不报错（1101–1110）；否则失败收尾 **先落库**（1119–1121）`fail_task`（1123）再 `error`（1125） |
| 11 | 1128–1153 | 成功收尾：**先** `clear_state`+`complete_task`（1132–1135）→ `_push_final_project_tree`（1142，sandbox 落盘产物兜底推树）→ `complete` 事件（1148） |
| 12 | 1157–1172 | except：先落库（1162–1167）再 `error`（1171） |
| finally | 1173–1225 | `ContextManager.on_turn_end`（全量压缩唯一入口）；`context_usage` 事件（1219）+ 会话 KV 回写（1221） |

**`_execute_unified`（1260–1533）**：todos 从 state_manager（恢复）或 context 取（1281–1292）；任务文本承诺文件种子化（1311–1321，`_seed_files_from_task_text` 100）；逐 todo：轮次上限截断 `_rounds_capped`（1325–1327）、`todo_start`（1339）、`_execute_todo_with_loop`（1349）、取消检查（1359）、`todo_complete`（1416）；收尾 `_check_promised_files` 兜底 + `_repair_pass` 补齐（1443）；`deliverable=answer` 的任务不承诺文件（1493–1496）。

**`_execute_todo_with_loop`（1534–2421，单 todo 的 Thought-Planning-Observation 循环）**：
- 终止/取消检查：1588–1595（`is_repair=True` 跳过终止判定，防补齐空转）；
- 轮次预算：默认 5 轮，缺件清单每缩短一次 +2、上限 16（1597–1613，注释含生产 task23/task82 取证）；重复调用防 3 连（1602–1604）；咨询类任务写文件拦截计数 `_file_block_count`（1607）；
- thought_context 组装后调 **`planner.plan_action_with_feedback`（1787）** —— 思考+规划合并的单次 LLM 调用；
- 事件：`thought`（1812）→ `planning`（1864）→ deliverable=answer 拦截写文件族（1877–1910，发 `observation`）→ 坏计划拦截 `build_plan_interception`（1918，模块级纯函数 32–47）→ `error`（1928/1941）→ `next_moves`（1948）→ 执行（`_execute_with_timeout` 2529 → `_execute_single_step` 2566）→ `_fast_observe` 观察快路径（2055–2072，命中免 LLM observe）/ LLM observe 兜底 → `observation`（2256）→ `project_tree`（2350）；
- 每个 action 后 `save_state` 断点（2697 失败只上报不拦执行）。

**其余函数地图（main_graph.py）**：模块级 `build_plan_interception`(32) `_walk_dir`(50) `_seed_files_from_task_text`(100) `_extract_fail_count`(116) `_read_files_snapshot`(152) `_norm_rel`(203) `_check_promised_files`(221) `_fast_observe`(301) `AgentState`(384) `_stop_result`(431)；`AgentGraph`(441)：`cancel`(494) `_check_cancelled`(507) `_check_termination`(517) `_budget_hint`(526，≤4 轮注入收敛指令) `_ensure_state_manager`(534) `_report_checkpoint_error`(547，发 `checkpoint_error` 事件 560；触发链 = `execution_state.py:407` 断点写库失败 → 回调接线 545) `_extract_files_from_result`(568) `_save_execution_node`(641) `_format_step_observation`(755) `_billed_payload`(1227) `_create_execution_context`(1239) `_ensure_session_task_dir`(2422) `_ensure_task_path`(2467) `_get_session_task_path`(2517) `_execute_with_timeout`(2529) `_execute_single_step`(2566，含写后读回/重复读跳过 + 磁盘回注) `_safety_check`(2734) `_detect_intent`(2744) `_plan`(2753，**死代码**：`self._plan(` 无调用点) `_all_steps_succeeded`(2764)/`_is_task_complete`(2773，**死代码**：无调用点) `_integrate_results`(2781) `_push_final_project_tree`(2804) `_finish_direct_answer`(2848) `_format_response`(2896) `_format_error`(2930) `_format_cancelled_result`(2944)。

### 1.2 nodes/ 六节点职责（app/agent/graphs/nodes/）

| 节点 | 行数 | 职责 | 生产调用点 |
|---|---|---|---|
| intent_detector.py | 330 | LLM 语义意图 + 关键词兜底（`KeywordIntentDetector` 302；LLM 置信度 <0.5 或异常降级，102/126–134）；输出 primary_intent/all_intents/confidence/reasoning/suggested_actions + **deliverable（未提交新增）** | `_detect_intent` main_graph:2746 |
| planner.py | 1833 | `create_quick_todos`（QUICK_TODOS_PROMPT，[CHAT] 标记）；`direct_answer`(668，未提交)；`plan_action`(689，**死代码**，无调用点，2026-12-19 已删)；**`plan_action_with_feedback`(869)** 思考+规划合并；`_build_correction_hints` 按 error_code 给修正策略；`_execute_skill_schema_block`(855–867) 参数 schema 注入 | main_graph:983/1022/1787 |
| executor.py | 52 | `loader.execute` 包装 + 旧 registry 兜底 —— **死代码**（2026-12-19 已删）：`self._executor` 仅实例化（main_graph:456），实际执行走 `_execute_single_step` → `get_loader().execute`（main_graph:2699–2701） | 无 |
| integrator.py | 400 | `integrate`（结果整合，main_graph:2784）+ `generate_completion_summary`（COMPLETION_SUMMARY_PROMPT，main_graph:1067）；`_format_todos_results` 按 todo_id 对齐（2026-11-25 修错位谎报） | main_graph:843/1067/2784 |
| guard.py | 107 | `Guard.check_input`：危险命令 + Prompt 注入检测 | `_safety_check` main_graph:2736 |
| replanner.py | 348 | 渐进式重规划（max_retries=3、跳过失败步骤、兜底）——**死代码**（2026-12-19 已删）：仅实例化（main_graph:471），全仓（含 tests）无调用点。时序图里的"失败→replanner"实际由 `plan_action_with_feedback` 的 feedback 修正段承担（planner:907–927） | 无 |

另：`llm_chat_mixin.py`(25) 是 Planner/Integrator/IntentDetector 共用的 `_llm_chat` mixin（2026-11-19 三份收敛）。

### 1.3 supervisor_graph.py / safety_graph.py / dynamic_subgraph.py（grep 调用点结论）

| 文件 | 行数 | 用途 | 生产路径？ |
|---|---|---|---|
| supervisor_graph.py | 457 | `SupervisorGraph.evaluate` 最终质量裁决，reject 即任务失败 | **在用**：main_graph:470 实例化、1047 调用 |
| safety_graph.py | 148 | `SafetyGraph`（16）独立安全图 | **死代码**（2026-12-19 已删）：全仓零 import/零调用，不在 `graphs/__init__.py` 导出（__init__.py:3–13 只导出 AgentGraph/SupervisorGraph/DynamicSubgraph）。输入安全实际由 nodes/guard.py 的 `Guard` 承担 |
| dynamic_subgraph.py | 323 | 分层并发执行 + 依赖环合并（105/203） | **生产路径未用**（2026-12-19 已删）：main_graph:459 实例化后从未调用（`self._dynamic_subgraph` 全仓仅 1 处）；仅 tests/test_agent/test_components.py:166 单测覆盖 |

> 结论：graphs/ 下真正进生产链路的只有 `main_graph.AgentGraph` + `supervisor_graph.SupervisorGraph`；`SafetyGraph`、`DynamicSubgraph`、`Replanner`、`Executor`、`Planner.plan_action`、`_plan/_is_task_complete` 均为死/闲置代码（grep 证据如上）——2026-12-19 已全部删除。

### 1.4 思考规划合并 `plan_action_with_feedback`（planner.py:869–1010）

- 动机（docstring 880–884）：原 think+plan 两次 LLM 调用共享上下文、think 全文被 plan 再读一遍（生产 57 步取证：45 次调用里 think/plan 各 16 次），2026-12-09 合并为一次。
- prompt 构造（932–987）：复用 `THOUGHT_PROMPT` 全文（规则 1–14 行为载体）剥掉收尾"请输出你的思考："（941–948，找不到时 warning 防双重收口）+ 失败 feedback 段（909–927，按 `last_error_code` 走 `_build_correction_hints`，MISSING_PARAM 时 JIT 注入全量 schema 927）+ 技能清单/参数 schema（901–905）+ 五行输出格式（980–987：思考/动作/参数/原因/目标文件），max_tokens=4608（997）。
- 回归测试：tests/test_agent/test_think_plan_merged.py（契约同上，"思考:"行抽取防污染动作正则）。

### 1.5 intent_detector 与 direct_answer（工作区未提交改动）

`git status` 实测 modified：main_graph.py、integrator.py、intent_detector.py、planner.py、agent.py 等（+ 新增 4 个测试文件）。要点：

1. **direct_answer 直答快路径**（2026-12-11 用户需求）：
   - `QUICK_TODOS_PROMPT` 增 [CHAT] 判定规则（planner.py diff 头部："纯文字问答标 [CHAT]"、"需要联网查最新信息的**不算** [CHAT]"）；`_parse_quick_todos` 识别 `"[CHAT]" in title.upper()`（planner.py:~618）→ 单条 `chat=True` 待办；
   - `Planner.direct_answer`（planner.py:668–687）：一次 `_llm_chat`（quality/0.3/3000 tok），明确"不调工具、不生成文件"；
   - 路由判定在 `execute` 6.0（main_graph:1006–1033）：**单条 chat 待办 + 任务文本未点名文件**才直答；点名文件/直答失败 → 降级统一引擎；
   - `_finish_direct_answer`（2848–2893）收尾顺序：`complete_task`（2882）→ `todo_complete`（2884）→ `final_summary`（2891）→ `complete`（2893）；
   - 契约测试：tests/test_agent/test_direct_answer.py（docstring 即契约 4 条）。
2. **intent_detector 新增 `deliverable` 字段**：仅用户明确点名要文件（"写成文件/保存到/生成报告文档"）→ "file"，否则 "answer"，LLM 未答/未知 → None 不拦截（intent_detector.py:190–199 diff + 82–93 prompt）。消费点（main_graph）：1493–1496（answer 不承诺文件）、1713、1877–1881（answer 时拦截 file_operations/code_generator 等写文件族计划 → 走 observation 拦截，防死循环 1607）。
3. 同批未提交：observe 快路径 `_fast_observe`（main_graph:301，消费 2055–2072；契约 tests/test_agent/test_observe_fast_path.py——写类成功且承诺文件全在磁盘→直填完成，免 LLM observe）、熔断半开（app/agent/skills/guard.py 改动；契约 tests/test_agent/test_breaker_half_open.py：豁免码不计熔断、冷却半开探测，TC-S16-15）。

---

## 2. SSE 事件协议（app/api/v1/endpoints/agent.py，1266 行）

### 2.1 事件类型全集：**17 种**（实测计数）

- **框架级 5 种**：`start`（384，data={task_id, task_path}）、`heartbeat`（525，30s 间隔）、`stopped`（485 "任务已被终止"/530 "任务已被用户中断"）、`error`（253 守卫拒绝/491 执行异常）、`complete`（467，结果 dict）。
- **on_step 透传 14 种**（`on_step` 在 352–381 原样转发 `event: {step_type}`）：`todos`(×3) `resumed` `todo_start` `todo_complete`(×2) `thought` `planning`(×2) `next_moves` `observation`(×2) `project_tree`(×2) `final_summary`(×2) `context_usage`(×2) `checkpoint_error` `error`(×7) `complete`(×2)（括号为 main_graph 内发点计数；2026-12-19 逐发点核对修正：此前脚本把注释/字符串出现次数误计为发点，todos ×4→×3、error ×6→×7、complete ×4→×2；各事件 data 字段清单见 docs/reference/sse-events.md）。
- **去重合并 = 17 种**（error/complete 两通道共用名字）。
- ✅ 已修（2026-12-19）：原 api-spec.yaml 与 overview.md §6.2 写"共 16 种"、少列 `checkpoint_error`（断点写库失败才发，main_graph:560；触发链 execution_state.py:407→回调接线 545）。两处已改口径 17 种并补 `checkpoint_error` 定义（reason/count/detail/session_id，每轮最多 3 条）；全 17 种逐发点字段核对清单沉淀于 docs/reference/sse-events.md（含两个易踩点：正常完成流里有两条 complete、图内 error 非终态）。

事件格式 `event: {name}\ndata: {json}\n\n`（agent.py:380）；出口统一 `output_guard.mask_server_paths_deep` 剥服务端绝对路径（378–381、468），DB/模型上下文存原文。

### 2.2 断连 / 取消处理

- **前端断连**（`asyncio.CancelledError`，agent.py:532–549）：若已有 final_summary 文本仍 `_schedule_persist` 落库（537–538）→ `running_task.cancel()` + `graph.cancel()`（544–547，`exec_state["finished"]`（436）为 True 则不再取消）→ `task_manager.stop_task`（548）→ re-raise。
- **_real_execute_task 的 CancelledError 分支**（479–486）：`task_manager.stop_task` + `_finalize_db_task(failed, "任务被取消")` + `cancel_signal.cancel` + 推 `stopped` 事件。
- **主动 abort**（`/abort/{task_id}`，594–620）：三连：`cancel_signal.cancel`（LLM 调用即刻感知）→ `task_manager.stop_task`（仅状态）→ `running_tasks` 取 `asyncio.Task.cancel()`（真正打断 await）+ `graph.cancel()`。
- **心跳循环兜底**（510–531）：`asyncio.wait_for(queue.get(), 30s)`；超时发 heartbeat，同时查 `task_manager.is_running` 不在跑就推 `stopped` 断流。
- **任务中断感知（图内）**：`_check_cancelled`（main_graph:507–515）查 task_manager 状态；cancel_signal 注册/注销（agent.py:417/497）。

### 2.3 先落库再推终态（硬约定）

- `agent.py:437–459`：`graph.execute` 返回后先 `_finalize_db_task(completed/failed)`（442–459）+ assistant 兜底落库（450–458），**最后才** `queue.put(complete)`（466）。注释（437–441）：前端收 `complete` 立刻断开→CancelledError 打断后置 await（2026-11-09/10/14 三次生产实测）。
- assistant 正文落库不走请求作用域：`on_step("final_summary")`/`complete` 捕获文本 → `_schedule_persist`（344–349）→ `_persist_assistant`（116，**独立协程 + 独立 DB 会话**）。
- 图内同约定：supervisor reject 先落库（main_graph:1050–1055）、失败收尾先落库（1114–1121）、成功收尾先 `clear_state`+`complete_task`（1128–1135）再发事件。
- 失败任务不误标 completed：`result.success=false` → `_finalize_db_task(failed)`（442–446）。

---

## 3. 故障排查手册素材

### 3.1 docs/reference/error-codes.md（173 行）结构

- §1 响应格式（AppException 统一信封 `{error,status_code,error_code,extra}`；422；500 脱敏；§1.4 裸 HTTPException 已清零 2026-11-17）；
- §2 **错误码总表 = 5 类**：认证 401（4 个）、权限 403（4 个）、资源 404/409（4 个）、请求 400/422（2 个）、服务 500/503（2 个）；
- §3 deps 层 401/403（已迁 AppException）；§4 HTTPException 留档对照；§5 **Agent SSE 流错误**（error/stopped/complete ↔ 落库状态表）；§6 新增错误码检查单（5 步）；
- §7 **工具层错误码（SkillResult.error_code，13 个）**，与 §2 并行不交叉（管循环内 correction，不走 HTTP）：
  `MISSING_PARAM` `INVALID_TYPE` `UNKNOWN_KEY` `TRUNCATED_JSON` `UNKNOWN_SKILL` `PATH_ESCAPE` `TIMEOUT` `EXEC_FAILED` `CONSECUTIVE_FAILURE` `RISK_DENIED` `AMBIGUOUS_SIDE_EFFECT` `SYNTAX_ERROR` `EXIT_NONZERO`。
  透传链（§7 自述）：loader/执行层 → `execution_result["error_code"]` → main_graph `last_error_code`（main_graph:1599）→ `planner._build_correction_hints` 按 code 分支；拦截链：planner `params_invalid` → `build_plan_interception`（main_graph:32）不进执行直接 correction。

### 3.2 一次失败的三处交叉定位（trace.py:1–9 docstring 明文）

三角：**DB execution_nodes + JSONL run 日志 + app.log**。

1. **logs/runs/{session_id}_{ts}.jsonl**（trace.py:33–47，turn 级；实测目录 130 个文件）：事件 `llm_call`（model/provider/latency_ms/prompt_tokens/completion_tokens/cost）与 `tool_call`（tool/ok/error_code/duration_ms/params 摘要）——字段已对真实样本核验；params 只存键名+大小（`params_digest`），request_id 贯通；无 session 不落盘。
2. **DB execution_nodes**：`_save_execution_node`（main_graph:641）逐步持久化，meta_data 含 duration_ms/error_code/request_id（docs/plans/tool-harness-upgrade.md 阶段六）。
3. **app.log**：loguru（app/utils/logger.py:56–80，10MB 轮转/30 天保留），每行带 `[{request_id}]`；LLM 调用打 `[LLM]` 行含 model/latency（app/agent/llm/factory.py:225）。路径配置 config.py:154–156 默认 `../logs/app.log`（.env:6 `LOG_FILE_PATH=../logs/app.log`）。**落点已于 2026-12-19 实测确认（C5 ✅）**：锚定 backend 目录（`logger.py _resolve_log_path`）= `<仓库根>/../logs/app.log`（本地 `程序/AiAgent/logs/app.log`，生产 `/www/wwwroot/aiagent/logs/app.log`），不随启动 CWD 漂移。曾有两坑已修：相对路径随 CWD 漂移、`logger.configure(handlers=[])` 清空 sink 致 app.log 长期 0 字节（回归 `tests/test_utils/test_logger.py`）；docker 部署注意见 §9.1。

可复现查法（已核字段，命令可直接跑）：
```bash
ls -t logs/runs | head                                   # 最近 turn 的 run 日志
grep '"ok": false' logs/runs/<session>_<ts>.jsonl         # 失败的 tool_call
grep '"event": "tool_call"' logs/runs/<file> | grep -v '"ok": true'
grep '\[LLM\]' <app.log路径> | tail -50                    # 每次 LLM 调用的 model/latency
grep '\[checkpoint_error\]' <app.log路径>                   # 断点写库失败
```

### 3.3 黄金门禁 run_golden.py（76 行，仓库根）

- 用法：`.venv/bin/python run_golden.py`（全量 `pytest tests/ -q`）；`.venv/bin/python run_golden.py --fast`（跳过真实 LLM 测试 `test_execute_creates_flask_blog`，run_golden.py:22–24）。
- 机制：解析 FAILED 行 → 与 `tests/golden_allowlist.txt`（实测存在，3 行）比对：**新增失败 exit 1**；清单内用例转绿会提示移除（65–68）。
- 规则（docstring，2026-11-13 用户定）：①新问题=先补用例进黄金集再修；②每次改动跑全部；③allowlist 是唯一允许失败清单且必须写原因；④转绿即移除。

### 3.4 scripts/ 目录清单

```
scripts/code_audit.sh     # 后端巡检（cron 每周）：ruff F821 未定义名、vulture 不可达代码、
                          # F401/F841 冗余、pylint R0801 重复、TODO/FIXME/HACK 计数；P0>0 退 1
scripts/migrate.sh        # Alembic 数据库迁移封装
scripts/smoke/            # 端到端冒烟（12 个脚本 + SMOKE.md）
```

**scripts/smoke/ 全部 12 个脚本**（SMOKE.md 表只列 8 个，另 4 个未进表）：

| 脚本 | 场景（SMOKE.md/文件 docstring） | 在 SMOKE.md 表 |
|---|---|---|
| dbg_flask.py | 本地端到端 Flask 博客真任务，5 待办全成功 | ✅ |
| smoke_anchor.py | 任务目录锚定，无跨任务泄漏 | ✅ |
| rmdir_smoke.py | 空目录自动清理 | ✅ |
| prod_batch_smoke.py | 生产批量并发创建（files 数组） | ✅ |
| move_e2e.py | 文件归类/移动 | ✅ |
| lg_stream_e2e.py | SSE 流式接口 200 + 正常终止 | ✅ |
| smoke_pathfix.py | 读不存在文件的路径修复回归 | ✅ |
| fullstack_flask_e2e.py | 两阶段真实场景（TC-S16-01） | ✅ |
| fastapi_batch_e2e.py | FastAPI 项目+读写行为验收（TC-S15-05，0 工具失败） | ❌ |
| four_errors_e2e.py | 四类常见错误事故回归（session_1795066602864，A1–A4） | ❌ |
| resume_e2e.py | 失败断点→"继续"→断点续跑（TC-S16-03） | ❌ |
| triple_fix_e2e.py | 三修生产复现（密钥迁 .env，P3 无探测失败） | ❌ |

跑法（SMOKE.md）：本地 `.venv/bin/python -m uvicorn app.main:app --port 8000` 起服后 `.venv/bin/python scripts/smoke/<脚本>.py`；生产 `scp` 到服务器 `cd /www/wwwroot/aiagent/AiAgent_backend_langgraph && .venv/bin/python3 <脚本>`；判据=脚本末行 PASS/FAIL。

生产排障常用命令汇总（均有出处）：
```bash
bash scripts/code_audit.sh                    # P0 巡检
.venv/bin/python run_golden.py --fast         # 提交前快验
grep '"ok": false' logs/runs/<turn>.jsonl     # 工具失败定位（trace.py）
grep '\[LLM\]' ../logs/app.log | tail         # LLM 打点（factory.py:225）
```

---

## 4. 任务目录 tasks/ 的组织与任务生命周期

- **根位置**：`get_tasks_dir()`（app/agent/skills/file_operations/skill.py:183–198）优先级 `TASKS_DIR` env > `LOCAL_STORAGE_PATH` env > `{仓库根}/tasks`。
- **命名**：`auto_project_<unix_ts>`（skill create/auto-create 追加 `_timestamp`；`_ensure_session_task_dir` main_graph:2450 `f"auto_project_{int(time.time())}"`）；其余前缀是测试/冒烟产物。**实测当前 435 个目录**：auto_project 129、edit_batch 61、move_batch_partial 59、test_project 59、move_batch_test 59、edit_batch_test 59、prefix_strip_test 3、limited_project 2、batch_write 2、sandbox 1、p0_exit 1。
- **目录内容**：任务产出的临时项目代码（如 `auto_project_1794385106/` 内 run.py/app/models.py/templates/…）；只放临时代码——禁生成 `.github/.cache`（commit a487b01 / 0c8ad86，sandbox 缓存外置 + 提示层引导）。
- **生命周期**：
  1. **创建/锚定**：file_operations 落盘时自建，或 `_ensure_session_task_dir`（main_graph:2422–2465）文件族动作前锚定；会话唯一 task_path，`_ensure_task_path`（2467–2515）强制覆盖 LLM 编造的 task_path、path 参数 `_norm_rel` 剥 `./`/`tasks/`/任务目录前缀防嵌套写盘（2503–2514）。
  2. **回写三件套**：`context_obj.task_path` + 内存 `session_task_paths`（agent.py:97）+ DB `SessionContext.task_path`（main_graph:2458–2462）。
  3. **读取/展示**：`_build_task_tree`（agent.py:702）+ `_walk_dir`（main_graph:50，dotfile 可见、.git/.venv/__pycache__ 隐藏，2026-11-22）；收尾 `_push_final_project_tree`（2804）全量推树。
  4. **清理**：会话删除级联删子表 + 磁盘任务目录（docs/plans/current-sprint.md §I 2026-11-18；agent.py `delete_session_by_query` 1048；生产曾清 2754 行 + 31 目录）；冒烟产物复测前手动清（SMOKE.md）。
- **任务状态（DB tasks 表）**：`TaskManager`（app/agent/task_executor.py）pending/running/completed/stopped/failed（14–20）；内存态 + 终态 fire-and-forget 落库（task_persistence.py）；`_finalize_db_task`（agent.py:102）写终态。**断点/轮次**：`ExecutionStateManager`（execution_state.py:93）save_state/load_state/clear_state/note_failure（329/410/465/482），30 轮上限 `AGENT_MAX_ROUNDS`（119，经 `_budget_hint` 第 26 轮起注入收敛指令 main_graph:526），截断后 `cap_restore`（roundcap_judge.py，LLM judge_continue 判"继续/新任务"，main_graph:958）。
