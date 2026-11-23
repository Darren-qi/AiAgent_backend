# AiAgent LangGraph 后端「上下文管理」子系统 · 代码链路说明

> 基于实际代码梳理（2026-11-19）。仓库：`AiAgent_backend_langgraph`
> 官方速查文档：仓库根 `README_CONTEXT.md`（规则↔配置↔扩展点）。

---

## 一、模块地图（每个文件/类一句话职责）

### 1. 核心子系统：`app/agent/context/`（可插拔 ContextManager）

| 文件 | 类/函数 | 职责 |
|---|---|---|
| `__init__.py` | — | 对外聚合导出（ContextManager、ContextConfig、ZhipuEmbedder 等 24 个符号） |
| `items.py` | `ContextItem` | 上下文项全元数据模型：10 种 `ItemType`（系统提示/约束/用户请求/当前任务/Thought/Action/Observation/知识/摘要/引用）+ `AttentionPosition`（HEAD/MIDDLE/TAIL）+ `LoadState` 两态（INDEX_ONLY 索引态 / LOADED 全文态） |
| | `PROTECTED_TYPES` | 固定保护类型集合（系统提示/约束/原始请求/当前任务），连同 `pinned` 永不淘汰 |
| | `effective_tokens()/placeholder_text()` | 当前实际 token 占用计算；masking 后占位符（保留工具名/参数摘要/token 数/一行结果，≈全文 1/10 保底 20） |
| `config.py` | `ContextConfig` / `RecallConfig` | 全部策略参数集中配置（预算、保护窗口、评分权重、触发词映射、关键工具白名单、外部存储选择、召回分层），带 `validate()` 校验 |
| `budget.py` | `count_tokens()` | token 计数：tiktoken cl100k 优先，缺失降级 CJK 加权 chars/4 估算 |
| | `calibrate()/calibration_ratio()` | 用 API 真实 prompt_tokens 校准 tiktoken 估算比例（glm 分词≠cl100k） |
| | `BudgetTracker` | 按比例的预算追踪：`trigger_tokens = max×trigger_ratio`、`target_tokens = max×target_ratio`、`over_trigger` 判定 |
| `scoring.py` | `Scorer` | 多信号保留价值评分：相似 0.4 / 新近 0.3（半衰期 5 step）/ 频率 0.2（10 次饱和）/ 大小惩罚 0.1；话题切换时覆盖权重（↑相似 ↓频率） |
| | `cosine()/ScoreBreakdown` | 余弦相似度（numpy 可选降级纯 Python）；可解释评分分解 |
| `masking.py` | `StepLevelUnloader` | step 级轻量卸载：只做 masking（占位符替换）+ offload（索引化），**禁 LLM 摘要/全量压缩** |
| | `Decision/MaskResult` | 单条处理决策（masking/offload/evict/compress + 原因 + 评分）的可解释记录 |
| `recall.py` | `RecallEngine` | 分层召回：触发词快层 → 向量阈值层（内存余弦零网络）→ 可选 LLM 层（默认关）；命中才 JIT 加载全文 |
| | `RecallResult` | 可解释召回结果（triggered_by / matched_triggers / loaded_ids / best_similarity / reasons） |
| `store.py` | `ExternalStore`(Protocol) | 外部存储协议：`put/get/exists`，卸载内容的保存与按引用恢复 |
| | `MemoryStore` | 进程内内存兜底实现（`mem://` ref） |
| | `PgSaverStore` | 基于 `PostgresSaver` 的持久化实现（`pgsaver://<session_id>/<seq>` ref，value 存 JSON） |
| | `get_store()/register_store()` | 存储注册表（配置 `external_store: memory|pgsaver` 选择） |
| `embedding.py` | `ZhipuEmbedder` | 智谱 embedding-3 同步客户端：批量 64、429/5xx 重试、2048 维校验；`embed_one` 失败返回 None（向量层优雅跳过） |
| `manager.py` | `ContextManager` | **统一入口**：注册/加载/召回/四个钩子/压缩/折叠，embed_fn、summarizer、store 全可注入 |
| | `BuildResult` | 一次 step 上下文构建结果（prompt / used_tokens / omitted / masked / recall / reasons） |
| | `CompressResult` | 一次压缩结果（reason=budget/turn_end/long_loop/manual / saved / offloaded / folded / decisions） |

### 2. 接线层：`app/agent/graphs/main_graph.py`（AgentGraph）

| 位置 | 职责 |
|---|---|
| `__init__`（L251-260） | 持有 `self._ctx_mgr`（每 turn 新建）、`_ctx_step` 计数器、`_ctx_compress_count`/`_ctx_floor`/`_ctx_peak`/`_billed_base_*`（用量计量，会话 KV 续读） |
| `execute()`（L582 起） | turn 生命周期（turn = 一次 execute 调用）：入口新建 ContextManager + `on_session_start`，`finally` 里 `on_turn_end` + context_usage 推送/落库 |
| `_execute_todo_with_loop()`（L1257 起） | step 循环（think→plan→execute→observe），三钩子的调用点，组 `thought_context` |

### 3. 最终消费方：`app/agent/graphs/nodes/planner.py`

| 位置 | 职责 |
|---|---|
| `Planner.think()`（L573） | 把 `thought_context` 塞进 `THOUGHT_PROMPT.format(context=...)` → `self._llm_chat(messages=[{role:user, content:prompt}])` —— **上下文最终进 LLM prompt 的位置** |
| `plan_action()` 等 | 同理以 prompt 拼接方式进 LLM（技能清单 JIT 注入是另一条独立的按需加载线） |

### 4. 跨轮记忆：`app/agent/memory/`（与 context/ 互补）

| 文件 | 类 | 职责 |
|---|---|---|
| `models.py` | `ConversationMessage / SemanticFact / EpisodicEvent / WorkingMemory` | 4 张 PG ORM 表：对话消息、语义事实、情景事件、工作记忆 |
| `pgsaver.py` | `PostgresSaver` | 上述 4 类数据的 PG 持久化读写（save_message/get_messages/save_working…） |
| `short_term.py` | `ConversationBuffer` | 最近 50 条对话缓冲（内存+异步落库） |
| `long_term.py` | `SemanticMemory / EpisodicMemory` | 事实键值 / 事件列表的长期记忆 |
| `manager.py` | `MemoryManager` | 记忆门面：消息读写、事实/事件存取、`get_context_for_llm()` |

### 5. 周边支撑

| 文件 | 职责 |
|---|---|
| `app/core/config.py` `Settings.context_*` + `build_context_config()` | 环境配置 → `ContextConfig` 的桥（全部可配无硬编码） |
| `app/api/v1/endpoints/agent.py` `_history_note/_load_hist_note` | 从 conversation_messages 取最近 6 条组「【历史对话】」块（每轮生成） |
| `app/agent/tools/session_context.py` | SessionContext KV 读写（`context_usage` 用量跨轮续读/回写） |
| `tests/test_context/` | `test_context_manager.py`（9 条必测）、`test_budget_150k.py`、`test_embedding.py` |

---

## 二、数据流：上下文从哪来 → 怎么加工 → 怎么进 LLM prompt

### 来源（三条线）

1. **本 turn ReAct 轨迹**：Thought/Observation 经钩子登记进 ContextManager（`items` 字典）；
2. **跨轮历史**：`conversation_messages` 表 → `_history_note` 组【历史对话】文本；
3. **会话 KV**（`context_usage`）：只做用量计量续读（压缩次数/用量 floor/计费基数），**不进 prompt**。

### 主流程（1 turn = `execute()` 一次调用；1 step = 一次 think→plan→execute→observe）

```
API 层 agent.py
  ├─ MemoryManager.add_user_message(task)          # 用户消息落库
  ├─ _history_note() 读最近 6 条 → 【历史对话】块
  └─ graph.execute(task, context={history_note, session_id, task_path, ...})
        │
execute() 入口（main_graph.py L669-719）
  ├─ 新建 ContextManager(cfg=Settings.build_context_config(),
  │                      embed_fn=ZhipuEmbedder().embed_one)   # 失败 → mgr=None 降级
  ├─ on_session_start(user_request=task)   # task 注册为 USER_REQUEST：HEAD、pinned、常驻
  └─ 会话 KV 续读：compress_count / 用量 floor / billed 基数（跨轮不归零）
        │
  ┌─ 每 step 循环 _execute_todo_with_loop ──────────────────────────┐
  │ (a) 组 thought_context：budget hint + history_note +            │
  │     任务目录锚定/文件清单 + 上一步失败信息 + 末轮强制交付提示     │
  │ (b) 【hook1】on_step_start(step, query=state.task)              │
  │     _proactive_prune   去重(同 tool+params 留最新)/过期卸载      │
  │     _embed_unloaded    给索引态项补算向量（每项一次）             │
  │     load_by_trigger    触发词→向量召回，命中才 JIT 加载全文       │
  │     重排组装           HEAD(系统/约束/请求)→MIDDLE(历史/知识)     │
  │                        →TAIL(当前任务)，超预算非保护项进 omitted  │
  │     → BuildResult.prompt 以「【本步上下文…】」追加进 thought_context │
  │ (c) planner.think(task, todo, thought_context)                  │
  │     → THOUGHT_PROMPT.format(context=thought_context) → LLM ★    │
  │ (d) executor 执行工具 → execution_result                        │
  │ (e) 【hook2】on_observation(obs_id, content[:4000], tool, ...)   │
  │     >40K 字符先截断存档留 ref → 登记 ContextItem(LOADED)          │
  │     → pending_obs 绝对保护 → 预算超 100% 触发 StepLevelUnloader：  │
  │       先 masking（占位符 / critical_tools 白名单一行摘要），       │
  │       不足再评分 offload（索引化+原文存外部）                     │
  │     → _embed_unloaded 补算向量                                  │
  │ (f) 每步推 context_usage SSE（used=max(上轮 floor, 真实峰值, 估算)）│
  └────────────────────────────────────────────────────────────────┘
        │
【hook3】execute() finally → on_turn_end()
  ├─ step 数 > 10 → _fold_trajectory()：轨迹折叠成结构化摘要项 folded_summary
  ├─ 超预算 → _compress() 分层降级：原文→工具结果摘要→元数据/引用
  │   （逐级降级；任何移除前先 store.put 原文挂 external_ref）
  ├─ 推 context_usage 收尾事件 + 写会话 KV（cc_ver=3）
  └─ mgr = None
        │
执行完：MemoryManager.add_assistant_message(result)  # 供下一轮 history_note
```

### 关键机制细节

- **重建式上下文**：上下文不是持续累积的历史，每个 step 按 token 预算从 `items` 重新构建；INDEX_ONLY 项只进 `omitted` 清单、不占 token、不预加载（JIT）。
- **两态加载**：INDEX_ONLY（轻量索引：id/类型/token/外部引用）↔ LOADED（全文）；召回/load 触发态切换。
- **Masking 占位符**：保留 tool、params 摘要、token 数、一行结果；占位 token ≈ 全文 1/10（保底 20）。`critical_tools` 白名单（read_file/write_file/sandbox）只降级为一行摘要、不做占位符替换。
- **可恢复保证**：任何内容被 masking/offload/evict/折叠前必 `store.put()` 原文并挂 `external_ref`；`load(id)` / `load_by_ref(ref)` / 召回可取回。Observation 还标记 `persisted=True`（已落 execution_nodes 表，双保险）。
- **多信号评分**（淘汰顺序依据）：similarity 0.4（embedding 余弦；未接 embedding = 中性 0.5 不偏置）+ recency 0.3（半衰期 5 step）+ frequency 0.2 + size_penalty 0.1；话题切换时 similarity↑0.55、frequency↓0.1。
- **分层召回**：① 触发词（`trigger_map` 命中直接加载，不再走向量）→ ② 向量阈值（只有存在索引态候选才计算 query 向量，省 HTTP；余弦 ≥0.5 取 top-5 JIT 加载）→ ③ LLM 判定层（默认关闭，成本控制）。
- **压缩分层降级**（仅 turn 后）：`_degrade_tier` 选择 summary 级（工具结果摘要，注入 summarizer 用 LLM、默认确定性一行）或 metadata 级（整项出上下文只留索引+引用）；从旧到新处理直到压回 `target_ratio`（50%）。
- **预算校准闭环**：`count_tokens` tiktoken 估算 ↔ `calibrate(actual, estimated)` 用 DeepSeek 后台真实 prompt_tokens 修正比例。

### 三条铁律（代码注释与 README_CONTEXT.md 明示）

1. 每个钩子都包 try/except —— **上下文管理失败只降级、绝不阻塞任务执行**；
2. step 级只允许 masking/索引化，**全量压缩/LLM 摘要只发生在 hook3（on_turn_end）**；
3. 任何被移除的内容必须 `external_ref` 可恢复（或 pinned/受保护类型）。

### 保护规则（masking 硬约束，`masking._protected`）

- 固定保护类型 / pinned 永不动；
- 最近 `protect_recent_steps=2` 个 step 的 Thought/Observation 不动；
- 当前 step 刚产生、尚未被 Thought 消费的 Observation（pending_obs）绝对不动；
- 被未完成 Action 依赖的 Observation 不动。

---

## 三、配置速查（`app/core/config.py` → `build_context_config()`）

| Settings 字段 | 默认 | 语义 |
|---|---|---|
| `context_max_tokens` | 128000 | token 预算（对齐 deepseek-chat 128K 窗口，上限=触发点，杜绝 400） |
| `context_compress_trigger_ratio` | 1.0 | 恰好用满 128K 才触发压缩 |
| `context_compress_target_ratio` | 0.5 | 压回 50% |
| `context_protect_recent_steps` | 2 | 最近 N step 保护窗口 |
| `context_turn_compress_min_steps` | 10 | turn 内 step 超此值 → 轨迹折叠 |
| `context_external_store` | memory | 外部存储：`memory` \| `pgsaver` |
| `context_recall_enabled` / `context_recall_mode` | True / trigger+vector | 召回开关与分层（off / trigger_only / trigger+vector） |
| `context_similarity_threshold` | 0.5 | 向量召回余弦阈值 |
| `obs_full_chars` | 40000 | 单条 Observation 进上下文的字符上限（超出截断存档留 ref） |

## 四、可观测性（可解释）

- `BuildResult`：每 step 构建结果可查（used/omitted/masked/recall/reasons）；
- `CompressResult`：`reason(budget|turn_end|long_loop|manual) / saved / offloaded / folded / decisions`；
- `ContextManager.decisions_log()`：全量决策文本（项/动作/原因/评分）；
- 运行日志：`[CtxMgr] turn 开始`、`[CtxMgr] step=N used=… omitted=… masked=…`、`[CtxMgr] turn_end …`；
- SSE `context_usage` 事件：used（真实 usage 单请求峰值，接续上轮 floor）/ ratio / compress_count（仅 100% 硬限压缩计数）/ billed_*（会话累计计费，cc_ver=3）。

## 五、扩展点（三个插拔位）

```python
ContextManager(
    cfg=...,                                     # 策略
    embed_fn=ZhipuEmbedder().embed_one,          # 向量层；无 ZHIPU_API_KEY → None 跳过
    store=PgSaverStore(...),                     # 外部存储（实现 put/get 协议后 register_store）
    summarizer=fn,                               # turn 级 LLM 摘要（默认不用，成本控制）
)
```

## 六、与 memory 子系统的关系（两条线的分工）

- `app/agent/context/` = **单 turn 内的 token 预算管理**（运行时、按 step 重组 prompt、卸载/召回）；
- `app/agent/memory/` = **跨轮持久化**（对话消息/事实/事件/工作记忆，PG 表）；
- 交汇点 ①：memory 的 `conversation_messages` → `_history_note` → thought_context（进 prompt）；
- 交汇点 ②：`memory/pgsaver.py` 的 `PostgresSaver` 可作 `PgSaverStore` 后端，承接 context 卸载原文（`context_external_store=pgsaver`）。

## 七、已知边界（一期不做，README_CONTEXT.md §7）

- AutoGen 后端（:8001）二期接入；跨会话知识库缺 embedding 列（待 pgvector 迁移）；
- embedding 为同步 httpx（钩子内每批一次 HTTP），async 化二期；
- `calibrate()` 钩子已留，待接 API 真实 prompt_tokens 校准。
