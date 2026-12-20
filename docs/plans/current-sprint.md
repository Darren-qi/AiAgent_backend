# 当前迭代（Sprint）

> 快照时间：2026-11-17｜分支：`master`｜基线提交：`1c8625c feat: 工具层 Harness 阶段七——热插拔与可观测依赖收口`
> 本文按仓库改动整理；完成一项勾一项，
> 合并后在文末"迭代记录"追加一行。规则见 [../conventions/testing.md](../conventions/testing.md)。
> 2026-11-17 更新：A–E 已全部提交（`36477e1`），工作区干净；新增 G 条目（工具层 Harness 七阶段）。
> 2026-11-18 更新：新增 H 条目（阶段八：写操作幂等 + 断点可靠性），工作区 17 改 + 8 新文件待提交。

## 迭代主题

**用户级 LLM 计费 + 失败断点续跑 + 规划参数守卫**——三条主线并行，全部围绕
"多轮长任务的可靠性与成本归属"。

## 任务清单

### A. 用户级 DeepSeek API Key（计费到人）

| 项 | 内容 |
|---|---|
| 目标 | 用户在「设置 → 通用设置」填自己的 DeepSeek key → 该用户所有 LG 后端 LLM 调用走自己的 key 计费；未填/查询失败回落系统 key，装载失败绝不阻塞任务 |
| 状态 | ✅ 已完成（2026-11-17 随 `36477e1` 提交，门禁全绿） |
| 实现 | `app/agent/llm/user_api_key.py`（contextvar 按 asyncio task 隔离，并发不串）；每 turn 开始在 `main_graph.execute` set，`factory.chat` DeepSeek 选型时读取注入；provider 按 key 复用专属 client |
| 存储 | `users.deepseek_api_key`，迁移 `alembic/versions/009_add_user_deepseek_api_key.py` |
| API | `GET/PUT /api/v1/users/profile/llm-key`（掩码返回 `sk-***3456`，空串=清除） |
| 测试 | `tests/test_agent/test_user_api_key.py` ✅ |

### B. 失败断点续跑（发「继续」恢复上轮未完成待办）

| 项 | 内容 |
|---|---|
| 目标 | 任务失败收尾不再清状态；下一轮由 `judge_continue` 判"继续/丢弃"——继续则复位失败待办续跑，新任务则丢弃断点 |
| 状态 | ✅ 已完成（2026-11-17 随 `36477e1` 提交，e2e PASS + 门禁全绿） |
| 实现 | 失败收尾改 `note_failure` + `failed_error` 落库；验收拒绝/异常三处收尾统一记断点；`edit` 支持 `files[]` 批量并兼容 `old_string/new_string` 键；**4 处终态事件重排为先落库再 emit** |
| 依据 | 生产现场 session_1794585775850（2026-11-14 01:39）：clear_state 导致字面量待办"继续"、edit 连续缺参 |
| 测试 | `tests/test_agent/test_resume_checkpoint.py`（10 例）✅、`scripts/smoke/resume_e2e.py` 本地 e2e PASS、TESTCASES `TC-S16-03` |

### C. Planner 参数守卫（坏参数不放行）

| 项 | 内容 |
|---|---|
| 目标 | 模型把大文件内容内联进参数 JSON 导致结构崩坏 → 执行必报"缺少 path"；现在解析层标记 + loader 层拦截 |
| 状态 | ✅ 已完成（2026-11-17 随 `36477e1` 提交；后续 Harness 阶段一~三在其上扩展 error_code 协议/RunGuard，见 G） |
| 实现 | A：SKILL.md frontmatter 补 `files/edits/paths/old_text/new_text/replace_all` + `operation_targets` 契约 + 调用须知，出错 JIT 注入"全量 schema+须知"（渐进第三级），三处规划 prompt 补"单次≤4文件/≤6000字"；B：`_parse_planning_response` 标 `params_invalid` 不放行 + `progressive_loader.execute` 按契约拦截回注 correction |
| 依据 | 生产 session_1794668306070（2026-11-14 23:00-23:06，5 次缺 path） |
| 测试 | `tests/test_agent/test_planner_params_guard.py`（6 例）✅、TESTCASES `TC-S16-04` |

### D. 用量追踪与会话计费

| 项 | 内容 |
|---|---|
| 目标 | LLM 真实 usage（token/费用）追踪并按会话聚合，支撑预算与计费展示 |
| 状态 | ✅ 已完成（2026-11-17 随 `36477e1` 提交，门禁全绿） |
| 实现 | `app/agent/llm/factory.py` usage 校准扩展、`router.py`/`types.py` 配套字段、`roundcap_judge.py` 轮次裁判增强、`budget.py` 预算联动 |
| 测试 | `tests/test_llm/test_usage_tracking.py`、`tests/test_agent/test_session_billing.py` ✅ |

### E. 缺件观察句第三轮迭代

| 项 | 内容 |
|---|---|
| 目标 | 缺件观察句首 = 本步状态 + 缺件问题（"本步操作已成功，但…尚未创建"），不再写"待办未完成"状态断言，仍带任务目录查找根 |
| 状态 | ✅ 已完成（含在本批） |
| 依据 | TESTCASES `TC-S4-09` 措辞更新（2026-11-14 第三次迭代） |
| 测试 | `tests/test_agent/test_promised_files.py` ✅ |

### F. 文档体系（本次新增）

| 项 | 内容 |
|---|---|
| 目标 | `docs/` 七件套：架构总览、模块边界、编码规范、测试规范、API 规范、错误码、本清单 |
| 状态 | ✅ 已完成（2026-11-16） |
| 交付 | `docs/architecture/{overview,boundaries}.md`、`docs/conventions/{README,testing}.md`、`docs/reference/{api-spec.yaml,error-codes.md}`、`docs/plans/current-sprint.md` |

### G. 工具层 Harness 升级（2026-11-17，独立计划）

| 项 | 内容 |
|---|---|
| 目标 | 工具层从"文本协议 + 手工 if"升级为"注册中心 + 守卫检查点 + 结构化错误 + 可观测"的 Harness，结构性消灭传参类错误 |
| 计划 | [tool-harness-upgrade.md](tool-harness-upgrade.md)（3 快改 + 7 阶段，执行记录已全部勾完） |
| 状态 | ✅ 已完成（阶段一~七全部交付，六条 Harness 标准全达成） |
| 交付 | 阶段一错误协议+拦截前移 `2eedc48`｜阶段二注册中心 9/9 `2eedc48`｜阶段三 RunGuard `2eedc48`｜阶段四动态白名单+prompt 同步 `53a54dc`｜阶段五瞬态重试+死代码清理 `0f9a165`｜阶段六 Trace 三角 `33f7ee4`｜阶段七热插拔+依赖收口 `1c8625c` |
| 测试 | 黄金门禁 229 passed 全绿；新增 test_tool_registry/test_tool_guard/test_skill_whitelist/test_transient_retry/test_trace/test_llm_trace/test_hotplug 共 38 例（另 test_planner_params_guard 扩 3 例）；真实 LLM 冒烟 dbg_flask PASS |

## 待办 / 下一步

- [x] 本批改动跑全量门禁 `.venv/bin/python run_golden.py`，退出码 0 后提交 A–E（✅ 2026-11-17：`36477e1` 提交，后续门禁持续全绿至 229 passed）；
- [x] Dockerfile 改用 `pyproject.toml` 安装（`pip install .`），清理 Flask 残留
      `requirements.txt`（✅ 2026-11-17：双 Dockerfile 改 `pip install .`、删
      requirements.txt、compose context `./backend`→`.`、新增 .dockerignore，
      `pip install --dry-run .` 验证通过；镜像构建待有 docker 环境复核）；
- [x] endpoints 中 ~20 处裸 `HTTPException` 分批迁移 `AppException` 子类（✅ 2026-11-17：20 处全迁 deps5/agent14/auth1，`raise HTTPException` grep 归零，401 保留 WWW-Authenticate 头，前端兜底增 `.data.error`，error-codes §1.4/§3/§4 同步）；
- [ ] `app/api/v1/router.py` 死代码清理（或恢复为唯一挂载方式，二选一收口）；
- [ ] AutoGen 后端（:8001）ContextManager 二期评估（设计文档待补，原 `CONTEXT_MANAGER_PLAN.md` 不存在）。

## H. 工具层 Harness 阶段八：写操作幂等 + 断点可靠性（2026-11-18）

### P0 写操作幂等：崩溃后重试不重复副作用
- **意图日志表** `app/models/action_journal.py` + `alembic/versions/010_add_action_journal.py`（op_key 唯一、status=running/done/failed/ambiguous、params/result 快照、两个索引）。
  ⚠️ 本地库没有 `alembic_version`（表由 `init_db` 的 create_all 建），**不要在这库上跑 `alembic upgrade head`**（会从 001 全量重放）；`upgrade head --sql` 也会在 003 离线取连接处崩，单步验证用 `upgrade 009:010 --sql`。
- **裁决树** `app/agent/execution_journal.py` → `EXECUTE / REPLAY / AMBIGUOUS_SIDE_EFFECT`：
  - 语义五级解析：`op_semantics[op]` → `*` → `retry>=1` → `risk=read` → **兜底 once（不可重放）**
  - `idempotent`：不写库，零开销
  - `once`：新 op 写 intent；`running` → AMBIGUOUS（崩溃/超时残留，宁可少做不可重做）；`done` 在 120s 新鲜窗口内重放、过期放行（避免老 done 误杀合法重跑）；**已判 ambiguous 一次后模型仍原样重发 = 知情决定 → 放行**（否则一次性操作永久卡死）
  - `conditional`：永远先做世界状态核验（技能 `verify_replay`）：True=重放结果（无快照也给 success）、False=放行重跑、None=退化按状态判定
  - DB I/O 全 fail-open；`_purge_stale()` 每进程每小时清 7 天前数据；`purge_session()` 供任务收尾清理
- **接线** `progressive_loader.execute`：摘 `_op_ctx` → 解析语义 → `open_journal` → replay/ambiguous 直接返回 → 正常执行后 `close_journal`；**CancelledError 不收尾**（残留 running 正是崩溃证据）。
- **file_operations**：SKILL.md 声明 read/list/write=idempotent、create=once、edit/move/delete=conditional；`verify_replay`（存在性核验，先过 `_is_safe_path`）；`_atomic_write_text()`（同目录 tmp + fsync + `os.replace`）接入 write/edit/create 三处，杜绝半截文件。
- **错误码闭环**：`TOOL_ERROR_CODES` 加 `AMBIGUOUS_SIDE_EFFECT`，guard 熔断跳过该码，planner 修正提示"先核验再决定，禁止原样重发"，`docs/reference/error-codes.md` §7 登记。

### P1 断点可靠性：save 失败不再静默
- **version 乐观锁**：`pgsaver.save_working(expected_version=…)` — UPDATE 带 `WHERE version=旧行`，rowcount=0 再走"只复活软删行"的 upsert；`ExecutionStateManager._version` 跟踪基线，冲突时采纳库里新基线重试一次，仍失败才计数上报。旧状态行无 version 键按 0 兼容。
- **save 失败上报**：`on_checkpoint_error` → `AgentGraph._report_checkpoint_error` → SSE `checkpoint_error`（每轮最多 3 条；回调异常吞掉；前端未订阅=无副作用）。
- **执行前 pending_action（写前快照）**：派发前 `begin_pending_action` + `save_state()` 落库，`finally` 清内存标记 → 进程在 action 中途被杀，库里留着"卡在哪一步"；恢复时 `prepare_resume` 写一条「【断点】上次中断时正在执行: X」并清标记。只存 action + params sha256 前 8 位，不存参数原文。
- **去掉重复 save**：main_graph 每次 action 后的第二次 `save_state()` 删除（同一轮白写一遍库）。
- **TaskManager 终态落库** `app/agent/task_persistence.py`：stopped/completed/failed 同步 UPDATE `tasks`（fire-and-forget、completed 不被覆盖、fail-open），`agent._finalize_db_task` 转调同一实现；**create 不落库**（行创建时本就是 running，重复写没有信息量，少一次连接占用）。启动 `init_db()` → `sweep_orphan_tasks()` 把超 2 小时的 running/pending 标 failed。

### 验证
- 新增 4 个测试文件：`test_action_journal`(30) / `test_checkpoint_version`(14) / `test_atomic_write`(7) / `test_task_persistence`(8)；全量 **289 passed, 29 skipped**（基线 229 passed）。
- 真实 PG 探针（跑完即清理）：CAS 首插/正常递增/冲突返回 0/旧行无 version 兼容 全过；journal running→done→fresh replay→ambiguous→verify True/False→purge_session 全链路全过。
- ⚠️ 墙钟时间：全量 286s，其中 `test_billed_accumulates_across_turns` 与 `test_agent.py` 三个 graph 用例占大头；同一条代码在不同次运行里 20s~150s 都出现过（user CPU 仅 2s，纯外部等待），**无证据表明与本批改动有因果关系**，已排除 `create` 落库这一项后仍复现。

## I. 会话删除级联清理（子表 + 磁盘任务目录）（2026-11-18）

### 背景（生产实测）
前端会话列表删除走 `DELETE /api/v1/agent/execute/?task_id=<session_id>`（`src/api/agent.js`
`session.delete` → `agent/index.vue:622`），旧实现**只删 sessions 一行**：子表与磁盘任务目录全留。
齐芸禾（uid=3，`qi.yunhe`）33 个测试会话实测遗留：execution_nodes 2028、session_files 476、
conversation_messages 115、session_contexts 48、working_memory 32、tasks 32，磁盘任务目录 31 个。

### 改动
- 新增 `app/agent/session_cleanup.py`：`cleanup_session()` = 收集目录名 → 删子表 →
  （可选）删 sessions 行 → `commit()` → 删磁盘目录。**先收集后删行**（目录映射在子表里）。
  - 目录映射两路：`session_contexts.context_key='task_path'`（权威）+
    `session_files.absolute_path` 的 `/tasks/<目录>/<文件>` 段兜底
  - 子表清单从 `information_schema` **动态发现**（schema 驱动，新子表自动覆盖），
    表名过 `^[a-z][a-z0-9_]*$` 才拼进 SQL；`sessions` 排除在外由调用方决定
  - 磁盘删除逐条校验：名字无 `/`、非 `.`/`..`、`resolve()` 后父目录必须叫 `tasks`、
    必须是目录、symlink 指到外面则跳过（防路径穿越/防顺手删目标）
  - **共享目录保护**：候选目录若被其它会话的 `task_path` 引用 → 跳过不删
  - 磁盘删除放在 `commit()` 之后：DB 失败可回滚重试，磁盘删了就没了
- `agent.py::delete_session_by_query` 改调 `cleanup_session(db, task_id, delete_parent=True)`，
  清理结果打日志；清理失败仍返回 200（与旧实现同级降级，不让删除按钮报错）

### 验证
- `tests/test_agent/test_session_cleanup.py` 15 用例（解析/路径安全/动态子表/编排/共享目录）
- `tests/test_api/test_session_delete.py` 2 用例（端点确实调用 cleanup + 清理失败不 500）
- 生产清理实录（先备份后删）：DB 2754 行 + 磁盘 31 个目录，10 张表验证全 0、
  `tasks/` 74 → 43 个目录；备份 `/home/ubuntu/aiagent_backups/20261118_220652`
  （`db_*.json` + `tasks_dirs.tar.gz`）

### 未覆盖
- `session.py::DELETE /{session_id}`（只删内存 dict 的旧接口，前端不用）未接级联
- 未做「启动时扫孤儿目录」的兜底（历史遗留的 42 个非本用户目录未动）

## 迭代记录

| 日期 | 内容 |
|---|---|
| 2026-11-27 | **任务目录不生成 .github/.cache（用户反馈）**：任务目录只放临时项目代码，不应出现仓库/CI 基建与缓存。取证：`.cache/pip/http-v2`=沙箱 HOME 锁任务目录 → pip 默认缓存 `$HOME/.cache/pip` 落盘（11-25 装 flask/pytest 时生成）；`.github/workflows/ci.yml`=模型在用户点名的 CI 任务里写的交付物。三层修：①sandbox `_build_env` 缓存外置——`PIP_CACHE_DIR`/`XDG_CACHE_HOME`→系统临时目录共享缓存（装包仍命中加速）、`PYTEST_ADDOPTS=-p no:cacheprovider` 关 `.pytest_cache`（系统无代码依赖 lastfailed，建缓存根失败退回旧行为不阻塞）；②`.cache` 进 `fs._HIDDEN_DIRS` 存量隐藏（对齐 .pytest_cache 同族）；③提示层引导（用户选定，不硬拦）：QUICK_TODOS 规则7 + THOUGHT 规则14——默认不把 .github/.git/CI 配置/.cache 当待办产出与写入对象，**用户点名要 GitHub Actions 等仍可写**（保上次 CI 任务可完成）。test_sandbox_execution +1、test_thought_rules +1、hidden `.cache` 矩阵；golden --fast 426 passed 全绿；TESTCASES TC-S16-14 |
| 2026-11-27 | **dotfile 回注吞点 + search_files 单文件硬拒（session_1795066602864 23:58 复测两连败）**：复测整体成功（3/3 待办 ✅、总结无「未完成」段——TC-S16-12 修复生效），但中途两连败。因果链：①`_read_files_snapshot` 的 `lstrip("./")` 按字符集剥离，`.github/workflows/ci.yml` 被剥成 `github/...` → 回注空串 → 误报"内容回注失败（文件可能已移动/删除）"并引导"用 list/search_files 核对"；②模型听引导对文件路径调 search_files → `skill.py` 硬拒"路径是文件不是目录"（ripgrep 本就收文件路径，duplicate_read 文案自己教的路走不通）→ 白烧两轮改走 sandbox 才完成。修：A) 只剥 `./` 前缀（while startswith，所有 dotfile 路径回注恢复）；B) search_files path 是文件时走单文件 grep（content/files 双目标、rel 相对任务根、无 pattern 命中自身）。test_p0_context_starvation +1、test_search_files +3；golden --fast 424 passed 全绿；TESTCASES TC-S16-13 |
| 2026-11-26 | **完成总结假未完成：结果截断 100 字切在 pytest 命令开头（session_1795066602864 CI 轮复盘）**：用户续跑「将 pytest 纳入 CI」——执行正常（8 节点 9 秒、ci.yml 真实落盘、task completed 零报错），但总结「未完成/受限」写"结果描述中 pytest 执行步骤内容被截断，未能确认完整命令与参数配置 + 尚未提供首次 CI 运行数据"，用户据此判断任务未完成。根因：`_format_todos_results` 结果摘要 `[:100]` 恰好切在 `python run_tests.py -v` 开头，总结 LLM 拿到半句如实报告输入残缺（prompt"如实说明"挡不住真残缺）；prompt 对该节无硬约束又诱导编造"缺验证数据"类未完成。修：截断 100→600（观察 reason 约 200-300 字全文进提示词）+「未完成/受限」硬规则（只准来自非 ✅ 待办/明确降级，节选截断与缺验证数据不算，全 ✅ 省略本节）。test_components 15 passed；golden --fast 420 passed 全绿；TESTCASES TC-S16-12。commit 85e5dd6 |
| 2026-11-26 | **前端单卡化：过程去卡片壳、仅结论保留 AI 助手卡（用户反馈）**：一轮对话出现两张 AI 助手卡（一张存过程一张存结论），过程不应是卡片形式、应直接显示在结果卡上方。来源取证：实时本是单卡（过程+结论同卡），**刷新回放时后端 `_load_db_messages` 把过程与正文拆成两条消息 → 各渲染一张 ProcessCard**。ProcessCard 内部拆两区统一实时/回放：`process-plain`（无边框无底色直接展示；执行中轻量标识行「AI 助手·执行中」，结束后折叠为「执行过程 · N 步」保留 TC-S17-03 折叠语义；步骤=complete/error 之外全部）+ `process-card`（唯一结论卡：complete 终稿/出错 error 步骤，徽标兼容历史正文卡 type=thinking 带 complete 也能亮已完成）；step-toggle 保留原始 index。回归 pw_single_card_layout 12/12（实时+回放双场景恰好 1 张卡、过程在卡外、卡内只有结果）+ pw_collapse_after_run 12/12 + pw_error_single_card 9/9 无回退；生产部署（idx-j8o8WWQR）+ 线上 8/8 PASS + 截图 prod_shot_single_card(_history).png。front commit 6285ad5；TESTCASES TC-S17-05 |
| 2026-11-25 | **前端体验双修：执行过程默认折叠 + 文件树横向滚动（用户反馈）**：①每轮回答完过程区全展开太长抓不住重点 → ProcessCard 折叠态：执行中不显示折叠行（实时可见），isRunning true→false 自动收起为「执行过程 · N 步」一行，折叠态保留结果（完成终稿/出错步骤）+ 执行计划随过程收起，点行展开/收起，历史消息加载即折叠；②右侧文件结构深层级展开后缩进把文件名挤出可视区 → file-tree-wrapper overflow-x + .file-tree width:max-content/min-width:100%，深树出 6px 横向滚动条、浅树不出（按需出现）。回归 pw_collapse_after_run 12/12 + pw_tree_hscroll 5/5；生产部署（FRONTEND_SWAPPED idx-dN3eCdRU）+ 线上 6/6 PASS + 截图 prod_shot_collapse/prod_shot_tree_hscroll。front commits 5b7cc24/7a4c4c5；TESTCASES TC-S17-03/04 |
| 2026-11-25 | **服务端绝对路径出口脱敏（用户安全反馈）**：过程信息直出 `/www/wwwroot/aiagent/tasks/...` 服务器路径（FileNotFoundError/traceback 原文），暴露部署结构有被恶意利用风险。`OutputGuard.mask_server_paths`：任务目录绝对前缀（get_tasks_dir，本地/生产同规则）→ 相对 `tasks/`；服务器根前缀（/www/wwwroot/、/home/ubuntu/、/root/ 等）剥除；`mask_server_paths_deep` 递归键值。出口接线全通道：SSE on_step/complete/error、get-session 回放（execution_nodes 存原文）、非流式 execute；DB 与模型上下文保持原文（mask 不写库）。用户示例路径脱敏后=`tasks/auto_project_1795066608/auto_project_1795066608`。golden --fast 369 passed；生产部署+10 passed+真实节点原文实测 PROD_MASK_OK；TESTCASES TC-S8-09。commit d569943 |
| 2026-11-25 | **P0 双修：duplicate_read 回注内容 + exit_N 带 stdout（session_1795066602864 19:44 四次复盘）**：重测仍失败——14 轮里约 5 轮零产出，预算烧尽时失败数已收敛到只剩 1 个用例。①守卫断粮：duplicate_read 前提"内容仍在上下文"被 ContextManager step 级 masking/长循环折叠打破（模型原话"我实际上并没有看到 test_main.py 的完整内容"却被告知禁止再读，4 轮空转只能赌猜 URL）→ 新增 `_read_files_snapshot` 跳过时从磁盘回注当前内容（cap 3500 对齐上下文注册 4000，超限截断+提示 search_files；缺失降级旧文案），data.content 与正常 read 同通道进观察/上下文。②exit_1 丢 stdout：pytest 摘要"3 failed, 8 passed"全在 stdout、error 只拼 stderr 的 deprecation warning，观察快路径把"用例跑挂"误报成"工具故障: 调整参数重试"→ skill 层 error 拼 stdout 尾部 2000 字符，observe 对 `exit_` 前缀改判"程序已执行但退出码非 0"+建议"按失败清单修复后重跑、禁止调参"（结构类错误旧契约不回退）。golden --fast 359 passed；生产部署+18 passed+真链路冒烟 ALL_SMOKE_OK；TESTCASES TC-S16-10/11。commit 5370972 |
| 2026-11-25 | **P2 测试失败数下降追加轮次预算（session_1795066602864 三修收尾）**：验证类待办「跑测试→修失败」不落盘新文件、缺失清单也不缩，两条既有实质进展都够不着，5 轮烧尽判失败（todo3：7 failed→修→ImportError→耗尽）。`_extract_fail_count` 纯函数解析 pytest（N failed / 全绿 N passed→0）与 unittest（failures=/errors= 并入），守卫从紧——含 failed/errors/traceback 混合输出返回 None 不给 0（防把续命发给倒退轮次）；循环体内取 sandbox stdout/stderr，失败数 7→3 触发 +2 轮封顶 16。golden --fast 352 passed；生产部署+19 passed；TESTCASES TC-S16-09。commit 01aa83e |
| 2026-11-25 | **完成总结待办错位谎报 + write 覆盖提示（session_1795066602864 16:34 二次复盘）**：用户重测后汇总报"待办 1 扫描执行失败、后续工作尚未开展"——DB 取证 todo 1/2 早已完成（node 5186/5198/5242 success=true）、测试文件全在，根因=`integrator._format_todos_results` 按位置 zip：断点恢复只执行 todo 3 时 results 仅 1 条，失败被扣到 todo 1 头上，LLM 据此编出"后续未开展"；且 summary 从结果外层取（真实在 `result.result.summary`）恒为空。P0 修：按 todo_id 对齐（id 缺失退回标题匹配）、未跑到的待办回退自身 status（此前轮次✅/本轮未执行/❌）、summary 取值层级修正、降级总结同修。P1 修：write 覆盖已存在文件返回 note（本次 extensions.py 被冲掉 db/csrf/migrate 导入、pytest 收集即 ImportError 的直接旁证；更短覆盖点名"确认含原有 import"）。附带修复生产任务目录 extensions.py（测试 7 failed→3 failed 8 passed，余 3 个真实失败留给重测）。golden --fast 346 passed；生产 venv 14 passed + ALIGN_OK；TESTCASES TC-S16-07/08。commit bdda88d |
| 2026-11-25 | **四类常见错误预防 + 前端单 AI 框（session_1795066602864 事故复盘 A1-A4+B）**：A1 执行期规划注入技能参数 schema + sandbox 正误示例（`_compact_skill_params_line`/`_execute_skill_schema_block`，PLANNING_PROMPT 加"运行测试→sandbox"小节）；A2 `_ensure_required_params` sandbox 别名重写（command/exec/script→code\|file 启发式，丢 workdir 系）；A3 sandbox file 模式 `-c`+runpy 注入任务根与脚本目录（保留 -E -s，修 `ModuleNotFoundError: No module named 'app'`）；A4 承诺种子收紧（`_seed_files_from_task_text` 扩展名白名单 19 个+带斜杠必收）+ 三端 prompt 回显承诺清单；B 前端 `emitRunError` 单卡漏斗（runErrorEmitted 防双发）+ `findLiveCard` 回扫 + agent.js 终态 error/超时只走 onError（一次回复只 1 张 AI 框，pw_error_single_card 9/9）。golden --fast 341 passed 全绿；前端 UI 顺手修：未登录只弹登录框去 toast、落地页截图加 macOS 三色窗外框。生产 DEPLOY_VERIFIED（rsync 后端 + 前端包交换 ts=20261125_150901；four_errors_e2e 两轮真 LLM ALL_PASS——四类错误零命中、缺件拦截后自愈 3 tests OK、生产 bundle 单卡断言 PASS，截图 prod_shot_landing_macframe/prod_shot_login_no_toast/prod_shot_error_single_card） |
| 2026-11-22 | **生产三修（session_1795066602864 事故复盘）**：P1 `.py` 写前两层语法闸（ast.parse + ruff F821——事故 config.py 语法合法、import 才 NameError，纯 ast 抓不住；validate-before-write 坏内容不落盘，`SYNTAX_ERROR` 走 observe 快路径零新管线）；P2 文件树 dotfile 可见（`utils/fs.is_hidden_entry` denylist 对齐 VS Code files.exclude 取代四处 `startswith('.')`；前端 FileTreeNode 置灰——线上实测 `theme/light.scss` 从未被入口 import、`--text-*` 变量不存在，var 补 `#999` fallback，主题接入是独立技术债）；P3 新建文件直写（THOUGHT 规则 6/10/11/13 拆"新建先读"歧义 + 文件不存在 hint 去"再读取"，消除创建前 read 空转）。新增 test_hidden_entries(7)+语法闸(6)；修 5 处夹具非法 Python 占位被闸拦截；golden --fast 320 passed 全绿；生产 DEPLOY_VERIFIED（md5 一致 + triple_fix_e2e 两轮真 LLM：轮2 零"文件不存在"探测、file_tree 含 .env、config.py import 干净、UI 截图 dotfile 置灰 #999） |
| 2026-11-19 | **c 层类型标注现代化**：ruff --fix 清旧式标注 1525 处（`Optional[X]`→`X \| None`、`List`→`list`、import 排序，纯语法换写法、零逻辑变化）+ 随之孤儿 `typing` import 248 处；F401/UP 系列仅剩 `__init__.py` 重导出 10 个（保留）；全量 309 passed/29 skipped；生产 SYNC_OK ts=20261119_122443 uploaded=148 → DEPLOY_VERIFIED（venv 3.12.3 导入冒烟过） |
| 2026-11-19 | **代码巡检+清冗余**：P0 修 3（reranker `datetime` 运行时炸点 / agent.py return 后死代码 / progressive_loader `SkillResult` 运行时实例化未导入）；ruff 清未用 import 150 + 变量 11（`__init__.py` 重导出保留）；删死模块 session.py（148 行与 agent.py 会话 API 重复）+ 两份死路由副本（router.py / v1 __init__，零消费方）+ utils/tasks.py 死脚手架 + `_extract_project_name` 正则穷举；LLMChatMixin 收敛 Planner/Integrator/IntentDetector 三份 `_llm_chat`；杂物清零（tasks/593 + logs/runs 43 + lgc*.json 5）；新增 `scripts/code_audit.sh`（P0>0 退 1）+ skill `backend-code-audit` + cron 每周一 09:00；309 passed，生产 DEPLOY_VERIFIED |
| 2026-11-18 | **会话级联清理**：删会话时一并删子表（information_schema 动态发现）+ 磁盘任务目录（路径校验/共享目录跳过）；生产清齐芸禾测试数据 2754 行 + 31 目录（已备份）；17 用例 |
| 2026-11-18 | **阶段八**：写操作幂等（action_journal WAL + 语义白名单 + 原子写）+ 断点可靠性（version 乐观锁 / save 失败上报 / pending_action 写前快照 / TaskManager 终态落库）；292 passed |
| 2026-11-17 | A–E 随 `36477e1` 提交；工具层 Harness 七阶段全部交付（`2eedc48`→`1c8625c` 共 5 个 feat commit），门禁 229 passed 全绿 |
| 2026-11-16 | 建立 docs 七件套；整理未提交改动为 A–E 五条主线 |
| 2026-11-14 | 断点续跑、planner 参数守卫、usage 计费三线开工（生产现场驱动） |
| 2026-11-13 | 黄金测试集建立（23 failed + 27 errors → 修复/隔离至全绿） |
