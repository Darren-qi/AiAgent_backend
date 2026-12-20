# 测试用例集（场景清单 · 人话版）

> 给谁看：任何人——看"场景+做什么+预期"就能懂系统被测了什么。
> 给谁用：开发者按场景**手动追加**用例（表格加一行 + 对应自动化函数）。
> 关系：本清单是目录；自动化本体在 `tests/*.py`，门禁 `run_golden.py`，手动冒烟在 `scripts/smoke/`。
> 任务级质量门禁：`evals/`（LLM-as-judge 评测，硬阈值+rubric，见 `evals/README.md`），case 用 `source:` 回链本清单编号。

状态标记：✅ 自动化（每次门禁自动跑）｜🟡 手动冒烟（scripts/smoke，改动涉及图/提示词/技能时跑）｜⏸ 已隔离（原因见 tests/test_api/conftest.py）｜✍️ 待补自动化（只有人工步骤，欢迎认领）

编号规则：`TC-场景-序号`，新用例接着往下编号，不复用旧号。

---

## S1 创建与文件读写（让 AI 建项目/读写文件，文件必须真实落盘）

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S1-01 | 一次创建多文件项目（app.py+HTML+配置）→ 3个文件真实存在且内容逐字正确 | test_file_operations::create_project_structure | ✅ |
| TC-S1-02 | 创建含嵌套目录的项目 → 子目录与文件都建出来 | test_file_operations::nested_directory_creation | ✅ |
| TC-S1-03 | 写单文件 → 落盘、返回 path/project_name/files 齐全 | test_file_operations::write_single_file | ✅ |
| TC-S1-04 | 读文件 → 内容与行号正确 | test_file_operations::read_file | ✅ |
| TC-S1-05 | 列目录 → 返回子项清单 | test_file_operations::list_directory | ✅ |
| TC-S1-06 | 删除文件 → 磁盘上真的消失 | test_file_operations::delete_file | ✅ |
| TC-S1-07 | 会话写入超上限 → 被拒绝 | test_file_operations::session_limit | ✅ |
| TC-S1-08 | 操作名别名（write→write_file 等）→ 同样生效 | test_file_operations::operation_aliases | ✅ |

## S2 批量并发（骨架一次建完，不用逐文件跑多轮）

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S2-01 | write 带 files 数组 → 多文件并发落盘、单个失败不影响其余 | test_file_operations::write_batch_files_parallel | ✅ |
| TC-S2-02 | read 带 files 数组 → 多文件并行读回拼接 | test_file_operations::read_batch_files_parallel | ✅ |
| TC-S2-03 | edit 带 edits 数组 → 多处局部替换一次完成（兼容 old/new 与 old_text/new_text） | test_file_operations::test_edit_batch_edits_array | ✅ |

## S3 移动与空目录清理（文件归类任务的核心）

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S3-01 | 基本移动 → 源消失、目标出现、内容不变 | test_file_operations::move_file | ✅ |
| TC-S3-02 | 目标已存在（含空目录目标）→ 按 shell mv 语义覆盖 | test_file_operations::move_overwrites_existing_dest / move_over_empty_shell_target | ✅ |
| TC-S3-03 | 目标参数用别名 destination → 同样生效 | test_file_operations::move_destination_alias | ✅ |
| TC-S3-04 | 源=目标同路径 → 幂等不报错 | test_file_operations::move_identical_target_idempotent | ✅ |
| TC-S3-05 | 移动搬空源目录 → 空目录自动删除（非空保留） | test_file_operations::move_cleans_emptied_source_dir | ✅ |
| TC-S3-06 | 删除清空父目录 → 空父目录自动删除（绝不碰任务根） | test_file_operations::delete_cleans_emptied_parent_dir | ✅ |
| TC-S3-07 | 🟡 手动：真实归类任务把散落文件全部移走、原位置不留文件、旧空目录消失 | scripts/smoke/move_e2e.py + rmdir_smoke.py | 🟡 |
| TC-S3-08 | move 带 files 数组 → 多文件一次搬完，键名混用（path/dest、from/to、src/dst）都认 | test_file_operations::test_move_batch_files_array | ✅ |
| TC-S3-09 | 批量移动一项源不存在 → 其余照常、note 记录失败项 | test_file_operations::test_move_batch_partial_failure | ✅ |
| TC-S3-10 | delete 支持 files=[{path}] 与 paths=[...] 批量，一项不存在其余照删 | test_file_operations::test_delete_batch_files_and_paths | ✅ |
| TC-S3-11 | 批量删除后空目录树级联清掉（css→static 整链），任务根与根文件保留 | test_file_operations::test_delete_batch_cascades_empty_dirs | ✅ |
| TC-S3-12 | move 搬空后源目录链级联清掉（app/static 空壳不残留），目标侧保留 | test_file_operations::test_move_cascades_empty_source_chain | ✅ |

## S4 路径锚定与定位（任务只能动自己的目录；找不到文件要给线索）

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S4-01 | 裸文件名实际在子目录（如 config.py 在任务根）→ 不误报"缺失" | test_promised_files（4条） | ✅ |
| TC-S4-02 | 真正缺失的文件 → 如实报告缺失 | test_promised_files::truly_missing_still_reported | ✅ |
| TC-S4-03 | 读不存在的同名文件 → 提示去同名子目录找，不裸猜路径 | test_file_operations::read_missing_suggests_same_name_in_subdir | ✅ |
| TC-S4-04 | 🟡 手动：开局注入任务目录锚定，search/list/read 不泄漏其他任务目录 | scripts/smoke/smoke_anchor.py | 🟡 |
| TC-S4-05 | 🟡 手动：读不存在文件的路径修复回归（不再一上来读根目录） | scripts/smoke/smoke_pathfix.py | 🟡 |
| TC-S4-06 | 归类移动后旧路径提及（app/x.py 实在 backend/app/）→ 不误报"不存在" | test_promised_files（slashed/exact 两条） | ✅ |
| TC-S4-07 | 提示词规则不丢：批量移动/先list再访问/失败重试/收尾核对（规则10-12） | test_thought_rules::test_thought_rules_present | ✅ |
| TC-S4-08 | 路径带任务目录名前缀（task/… 或 tasks/task/…）→ 剥前缀在任务目录内解析，不嵌套出 task/task/…、不落 tasks 根 | test_file_operations::test_path_with_task_dir_prefix_resolves_inside_task | ✅ |
| TC-S4-09 | 缺件观察句首=本步状态+缺件问题（"本步操作已成功，但…尚未创建"，2026-11-14 第三次迭代），不写"待办未完成"状态断言，仍带任务目录查找根 | test_promised_files::test_miss_message_puts_task_dir_first | ✅ |
| TC-S4-10 | ✅ 单测：任务文本承诺种子收紧 + 承诺清单注入（生产 2026-11-25 session_1795066602864 假缺失拦截）。`_seed_files_from_task_text` 纯函数：带 `/` 路径必收、裸 word.ext 须扩展名白名单（py/js/ts/vue/md/json 等 19 个），散文点号（e.g./域名 example.com/版本号）不入承诺集；每轮回显【本任务已承诺产出文件】到思考/计划/观察三端 prompt（已在现有清单的无需再提、不新增就不要点名）。_check_promised_files 存在性逻辑不动（TC-S4-01..06 契约） | tests/test_agent/test_promised_files.py 新增 4 例（散文/版本号排除、路径与白名单裸名收录、白名单外裸名排除、注入点源码契约） | ✅ 2026-11-25 本地 10 passed |
| TC-S7-06 | 写后读回硬跳过：上一动作 write+read 文件⊆刚写列表→不执行并给跳过反馈；读别的文件、edit 后依赖读不受影响（3例） | test_readback_guard | ✅ |
| TC-S7-07 | 重复读硬跳过+退轮：同 turn 同文件第2次 read→跳过并强指令动手（4例，含 turn 重置后首读不误伤、循环层退轮源码断言）；现场=第三轮 5 轮全 read 烧光判失败 | test_duplicate_read_guard | ✅ |

## S5 搜索文件（按内容/文件名找东西）

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S5-01 | 打开搜索默认读第一页带行号；offset 续读；小文件一页给完 | test_search_files（default_read/offset/small_file） | ✅ |
| TC-S5-02 | 按内容搜索 → 返回文件+行号+片段 | test_search_files::content_search_returns_file_line_snippet | ✅ |
| TC-S5-03 | count/files_only 输出模式、glob 过滤、文件名模式兜底 | test_search_files（output_mode×2/glob×3/mode_alias/type_alias） | ✅ |
| TC-S5-04 | 路径逃逸（跳出任务目录）→ 拒绝 | test_search_files::path_escape_rejected | ✅ |
| TC-S5-05 | 非法正则 → 报错不崩；缺 pattern → 列目录；零命中 → 明确提示 | test_search_files（invalid_regex/missing_pattern/zero_hit） | ✅ |

## S6 局部编辑（精确替换代码片段）

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S6-01 | 原文唯一命中 → 替换成功 | test_file_edit::unique_replace | ✅ |
| TC-S6-02 | 原文找不到 → 报错（不静默） | test_file_edit::not_found_error | ✅ |
| TC-S6-03 | 多处命中不带 replace_all → 拒绝；带了 → 全换 | test_file_edit（multi_hit/replace_all） | ✅ |
| TC-S6-04 | 缺 old_text 参数 → 明确报缺参 | test_file_edit::missing_old_text_param | ✅ |
| TC-S6-05 | 文件不存在/路径不安全 → 拒绝 | test_file_edit（nonexistent/path_safety） | ✅ |
| TC-S6-06 | edit 别名与多行原文精确匹配 | test_file_edit（alias_maps/multiline） | ✅ |

## S7 ReAct 失败反馈与完成判定（工具失败必须回传给模型迭代）

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S7-01 | 工具执行失败 → 观察快路径带错误原文+「调整参数重试」，下一轮可修正 | test_observation_parse::observe_tool_failure_fast_path_no_llm | ✅ |
| TC-S7-02 | 完成状态行判定：完成/未完成/部分完成/无状态行 → 结论都不误报 | test_observation_parse（status_line×6） | ✅ |
| TC-S7-03 | 🟡 手动：真实任务里某步失败后，下一轮思考必须引用错误并重试原动作（不许只读绕圈烧轮次） | 生产节点日志核对（2026-11-13 案例：N3015失败→N3017分析→重试） | 🟡 |
| TC-S7-04 | 批量写参数被输出上限截断降级 raw → 抢救 files[] 完整元素照常落盘，截断元素丢弃 | test_file_operations::test_execute_recovers_truncated_raw | ✅ |
| TC-S7-05 | 规则13：新建文件写完不读回确认（只许依赖读/覆盖前读/排障读），减少无谓交替轮次 | test_thought_rules::test_thought_rules_present | ✅ |
| TC-S7-06 | 阶段一·快改1：params_invalid 坏计划在 main_graph 被 `build_plan_interception` 拦截不进执行，返回结构化 error_code（缺目标参数→MISSING_PARAM、非对象→INVALID_TYPE）；正常计划不拦 | test_planner_params_guard::test_params_invalid_intercepted_with_error_code | ✅ |
| TC-S7-07 | 阶段一·error_code 协议：loader 拦截坏参数→SkillResult.error_code=MISSING_PARAM、未注册技能→UNKNOWN_SKILL；skill 内"缺少…参数"文案在 loader 出口统一改写为 code，未分类错误保持 None 走字符串兜底 | test_planner_params_guard::test_error_code_protocol_on_loader_rejections | ✅ |
| TC-S7-08 | 阶段一·correction 按 code 触发：`_build_correction_hints` 优先按 error_code 分支（文案不匹配也命中）、code 优先于字符串、无 code 时字符串兜底不回归、EXEC_FAILED 仅最后兜底 | test_planner_params_guard::test_correction_hints_branch_by_code | ✅ |
| TC-S7-09 | 阶段五·瞬态重试：retry=1 的 search 瞬态失败退避重试 1 次后成功；写类 retry=0 只调 1 次；重试耗尽回 EXEC_FAILED 并计熔断；结构类拒绝（MISSING_PARAM）不重试 | test_transient_retry（4 例） | ✅ |
| TC-S7-10 | 阶段五·死代码清理与文案：`_execute_sequential_with_retry/_retry_step/_execute_parallel_with_deps/_observe_execution/_handle_partial_failure/_emergency_recovery/_build_execution_layers/_generate_step_analysis` 与 main_graph registry fallback 全仓引用归零；重复调用 break 的 summary 报"相同调用重复达到上限"而非误报"达到最大循环次数"（轮次显示真实预算 _round_budget） | grep 归零 + 既有循环用例不回归（门禁） | ✅ |

## S8 安全与守卫（危险请求拦截、正常请求放行、不越界读写）

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S8-01 | 危险命令（rm -rf 等）→ 拦截 | test_agent::InputGuard（sanitize等） | ✅ |
| TC-S8-02 | SQL/XSS 文本**不误杀**（任务文本是数据），但注入检测器本身可用 | test_agent（sql_injection/xss_attack） | ✅ |
| TC-S8-03 | API Key 等敏感信息 → 检测+掩码 | test_agent（api_key_detection/mask_sensitive） | ✅ |
| TC-S8-04 | 正常内容 → 放行不拦 | test_agent（normal_content）+ test_components（guard normal） | ✅ |
| TC-S8-05 | 提示注入句式 → 警告不拦截（现契约） | test_components::guard_check_prompt_injection | ✅ |
| TC-S8-06 | 绝对路径逃逸（想写到任务目录之外/文件系统根）→ 拒绝 | test_file_operations::safe_path_check | ✅ |
| TC-S8-07 | 阶段三·RunGuard 五道关卡：未注册→UNKNOWN_SKILL、契约缺参→MISSING_PARAM（保留"参数结构异常"文案）、结构类型错→INVALID_TYPE、未知键一期仅告警放行、路径逃逸（绝对系统路径/..//批量 files[]）与非法 URL 协议→PATH_ESCAPE | test_tool_guard（unknown/missing/type/unknown_key/path/url 6 例） | ✅ |
| TC-S8-08 | 阶段三·熔断与审批门：连续失败≥2 第 3 次 begin 拒（CONSECUTIVE_FAILURE）、成功清零恢复；APPROVAL_MODE=deny 拒 write/exec/network（RISK_DENIED）而 read 放行、默认 auto 不拦；finish 记审计（duration_ms/error_code）供阶段六 JSONL；loader.execute 挂载点透传结构化 code | test_tool_guard（breaker/approval/loader/audit 4 例） | ✅ |
| TC-S8-09 | ✅ 单测：服务端绝对路径出口脱敏（2026-11-25 用户反馈：过程信息出现 /www/wwwroot/aiagent/tasks/... 服务器路径，暴露部署结构有被恶意利用风险）。`OutputGuard.mask_server_paths`：任务目录绝对前缀（get_tasks_dir，本地/生产同规则）→ 相对 tasks/、服务器根前缀（/www/wwwroot//home/ubuntu//root/ 等）剥除；`mask_server_paths_deep` 递归 dict/list/tuple 键值。出口接线源码断言：SSE on_step/complete/error、get-session 回放、非流式 execute 全过脱敏；DB 与模型侧保持原文（mask 函数体内不写库）。用户示例路径脱敏后为 tasks/auto_project_... | tests/test_api/test_path_mask.py 10 例（前缀剥除×3/相对路径不动/空值/deep 递归/出口接线×4/不写库） | ✅ 2026-11-25 本地 10 passed |

## S9 上下文预算（长对话不爆内存、关键信息不丢）

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S9-01 | 128K 预算配置默认值正确、超线才触发压缩 | test_budget_150k（4条） | ✅ |
| TC-S9-02 | 压缩只在轮次结束做；钉住消息/最近观察/待定观察永不被压缩掉 | test_context_manager（compress/pinned/recent_obs/pending 等） | ✅ |
| TC-S9-03 | 压缩前先脱敏；观察超长截断且原文可追溯 | test_context_manager（masking/observation_truncated） | ✅ |
| TC-S9-04 | 按引用卸载/恢复、预取按需加载、去重与过期清理 | test_context_manager（offload/no_preload/prune） | ✅ |

## S10 向量与记忆召回

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S10-01 | 嵌入按序、按64分批、429重试、维度不匹配降级 | test_embedding（embed_sorts/batches/retries/dimension） | ✅ |
| TC-S10-02 | 向量层关闭/缺 key/单条失败 → 不阻塞主流程 | test_embedding（off/missing_key/graceful 等） | ✅ |

## S11 LLM 配置与用量

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S11-01 | 模型配置与请求体构造正确 | test_llm（create_config/create_request） | ✅ |
| TC-S11-02 | 预算检查、用量记录、状态查询 | test_llm（check_budget/record_usage/get_status） | ✅ |
| TC-S11-03 | 路由器与可用模型/策略枚举 | test_llm（create_router/available_models/strategies） | ✅ |
| TC-S11-04 | 阶段六·LLM 打点：factory.chat 每次调用产出 loguru `[LLM]` 行（model/latency_ms/prompt_tokens/completion_tokens/cost，进 app.log）+ JSONL `llm_call` 事件（含 request_id） | test_llm_trace（2 例） | ✅ |

## S12 API 接口

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S12-01 | 健康检查双段路径返回 200 | test_endpoints::health_check | ✅ |
| TC-S12-02 | 登录（username_or_email 字段）成功/凭据错误 | test_endpoints（login×2） | ✅ |
| TC-S12-03 | 任务执行接口带 token 可调、无 token 401 | test_endpoints（agent_execute×2） | ✅ |
| TC-S12-04 | 会话创建、记忆读取接口可用 | test_endpoints（create_conversation/get_memory） | ✅ |
| TC-S12-05 | ⏸ 注册/登录全量/帖子/用户管理 27 条：缺 client fixture 且会写真实库，启用前先建隔离测试库 | test_auth/test_posts/test_users | ⏸ |
| TC-S12-06 | ⏸ 登录成功(有账号)用例：依赖真实库已有 testuser（本地碰巧有=环境假绿） | test_endpoints（TestAuthEndpoint 2条） | ⏸ |
| TC-S12-07 | 阶段六·回放补字段：get-session 过程卡 next_moves 带 duration_ms/error_code、全步骤带 created_at（meta_data 组装链路已落库） | 手动核对接口返回（组装逻辑在 agent.py 闭包内，无单测面） | 🟡 |
| TC-S12-08 | 统一错误信封：裸 HTTPException 清零（deps5/agent14/auth1 → AppException 子类），401 返回 `{error, error_code: UNAUTHORIZED}` 无 `detail` 且带 `WWW-Authenticate: Bearer` 头；前端错误读取兜底增 `.data.error` | test_endpoints::test_agent_execute_without_auth（信封断言）+ 全仓 `raise HTTPException` grep 归零 | ✅ |

## S13 周边服务（通知/存储/社交/用户）

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S13-01 | 通知：管理器创建、渠道未配置不发、定时通知参数正确 | test_notification（3条）+ test_email（2条） | ✅ |
| TC-S13-02 | 存储：上传本地/下载/删除/列文件（dict 契约） | test_storage（upload_local/download/delete/list） | ✅ |
| TC-S13-03 | 社交：管理器与飞书/企微渠道创建、无渠道时提示 | test_social（3条）+ test_platforms（2条） | ✅ |
| TC-S13-04 | 用户服务：按标识查用户、创建用户（注入 db） | test_user_service（get_user/create_user） | ✅ |

## S14 子图执行与技能装载

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S14-01 | 子图顺序执行 2 步 → 每步成功、结果齐 | test_components::sequential_execution | ✅ |
| TC-S14-02 | 多结果整合：单结果/多结果都成文 | test_components（integrate×2） | ✅ |
| TC-S14-03 | 技能装载：初始化、元数据、匹配、参数校验 | test_components（bootstrap/metadata/match/validate） | ✅ |
| TC-S14-04 | 阶段二·注册中心 9/9：全部内置技能声明 risk/stage/operation_targets/usage（核心度量 1/9→9/9），timeout/retry 非负 | test_tool_registry::test_nine_nine_metadata_complete | ✅ |
| TC-S14-05 | 阶段二·契约与校验：`*` 通配契约拦无 operation 技能的缺参（http_client 缺 url/search 缺 query/sandbox 无 code·file），file_operations 显式 op 契约不回归；非法 risk/stage 解析层 raise、缺失仅 warning 软约束 | test_tool_registry（star_contract/invalid_risk/missing_warns） | ✅ |
| TC-S14-06 | 阶段二·查询 API：get_by_stage（规划期不含 sandbox/notification）、get_by_risk（exec={sandbox}）、get_guard_meta 切片（未注册 None） | test_tool_registry::test_registry_query_apis | ✅ |
| TC-S14-07 | 阶段四·动态白名单：stage="plan" 只读集注入（验收：规划期 prompt 不出现 file_operations/sandbox/http_client 等 write/exec/network 类）；stage=None/execute 全量 9/9 不回归；tool_deny_risks 黑名单（network,exec）生效且默认空不回归；planner 调用点透传 | test_skill_whitelist（plan_stage/execute_default/deny_risks/pure/planner_pass 5 例） | ✅ |
| TC-S14-08 | 阶段四·prompt 同步试点：file_operations 参数段从 frontmatter 渲染（全量参数键+usage 规则"不能是 Python 代码/≤4文件"+operation 枚举），替代 prompt 硬编码段防双份漂移 | test_skill_whitelist::test_render_skill_params_from_frontmatter | ✅ |
| TC-S14-09 | 阶段六·Trace 最小闭环：run 日志（无 session 禁用、路径 `{session}_{ts}.jsonl`、request_id 贯穿、params 只存摘要不存全文）；guard.finish 返回 duration 事件；loader 出口 duration 挂 SkillResult.metadata + JSONL `tool_call`/`guard_deny` 事件 | test_trace（7 例） | ✅ |
| TC-S14-10 | 阶段七·热插拔：register_skill_executor 运行时注册→立即可调用；disable_skill 下架→guard 白名单拒 UNKNOWN_SKILL、prompt/查询 API 同步剔除、enable 恢复；skill.py mtime 变化→下次加载 importlib.reload（未变不重复 reload）；未知名下架/恢复返回 False | test_hotplug（4 例） | ✅ |
| TC-S14-11 | 阶段七·依赖收口：pyproject 移除零接入的 opentelemetry×3 + langfuse 声明（代码 grep 零引用），overview.md 可观测行同步 | pyproject diff + grep 归零 | ✅ |
| TC-S14-12 | ✅ 单测：sandbox file 模式任务根进 sys.path（生产 2026-11-25 session_1795066602864：`python -E -s tests/test_models.py` 的 sys.path[0]=tests/、-E 屏蔽 PYTHONPATH → `ModuleNotFoundError: No module named 'app'`）。`_build_file_argv` 改 -c+runpy 包装：cwd=任务根使 sys.path[0]=''、插脚本父目录保同目录 import、run_name='__main__'；-E -s 隔离语义与 code 模式 -I 不动 | tests/test_agent/test_sandbox_execution.py 6 例（argv 隔离标志、脚本目录注入、任务根+同目录 import 真跑、__main__ 分支、PYTHONPATH 不泄漏、code 模式 -I） | ✅ 2026-11-25 本地 6 passed |

## S15 真实 LLM 任务端到端（走完整 ReAct）

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S15-01 | 简单任务/带上下文任务执行完成 | test_agent（execute_simple/with_context） | ✅ |
| TC-S15-02 | 搭 Flask 博客完整任务 → 待办全成功、骨架落盘 | test_agent::execute_creates_flask_blog | ✅ |
| TC-S15-03 | 🟡 手动：本地搭博客全流程冒烟（5待办全成功） | scripts/smoke/dbg_flask.py | 🟡 |
| TC-S15-04 | 🟡 手动：生产批量并发创建（节点日志"批量写入 N/N"） | scripts/smoke/prod_batch_smoke.py | 🟡 |
| TC-S15-06 | 🟡 手动：「创建一个fastapi项目」→ 完成+0工具失败+磁盘fastapi证据；行为面断言按**真读**算（节点数−观察"已跳过读取"跳过数）：批量写入≥1、真写后确认读≤1、真读≤6、连续只读轮≤2、单文件真读≤2；跳过次数(jumps)与批量写段数打印报告 | scripts/smoke/fastapi_batch_e2e.py | 🟡 |
| TC-S15-05 | 🟡 手动：SSE 流式接口事件流正常终止 | scripts/smoke/lg_stream_e2e.py | 🟡 |

## S16 用户常用真实场景（两轮连贯手动流程）

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S16-01 | 🟡 手动：轮1「创建一个Flask博客项目」→ 中间流程 0 次工具执行失败；轮2「将前端改为vue3框架，后端改为FastAPI框架，并将现有文件归类到前后端目录」→ 正确归类、根目录恰好只剩前后端两个子目录、前端有 .vue、后端有 fastapi 证据 | scripts/smoke/fullstack_flask_e2e.py | 🟡 |
| TC-S16-02 | 🟡 手动：三轮连贯对话，第3轮是修复类任务（给已有项目挂组件/补路由）→ 待办成功收尾，过程区不出现连续重复读导致的"5轮全read达到最大循环次数"空转（生产 2026-11-14 00:12 现场，session_1794585775850；配套自动化=TC-S7-07） | 手动复现：连续3轮发消息，第3轮让系统改已有文件，核对无重复读空转 | 🟡 |
| TC-S16-03 | 🟡 手动：任务失败收尾后发「继续」→ 期望恢复上轮未完成待办继续执行且全程0次工具执行失败；现场（生产 2026-11-14 01:39，session_1794585775850）：失败收尾 clear_state 清掉未完成事项→生成字面量待办"继续"→edit 用 files[] 批量形态连续2次报"缺少 path 参数"（01:39:12/01:39:32）→0文件改动却标✅完成。**已修（2026-11-14）**：①失败收尾不再 clear_state，改 note_failure+failed_error 落库，下一轮 cap_restore 由 judge_continue 判续/弃（继续→复位失败待办续跑；新任务→丢弃；截断续跑原行为不变）②edit 支持 files[] 批量且兼容 old_string/new_string 键 ③失败/验收拒绝/异常三处收尾统一记断点 ④先落库再发终态事件（e2e 首跑实测：前端收到 complete/error 即断开→本任务被 cancel→后置 await 被打断→断点没清+任务误标"任务被取消"；已按 agent.py「先落库再通知前端」原则把4处终态事件重排为先持久化再 emit） | tests/test_agent/test_resume_checkpoint.py（断点落库取回/续/弃/截断回归/直通 共10例）+ test_file_operations::test_edit_batch_files_array（原 xfail 已转正）+ scripts/smoke/resume_e2e.py（真实两轮 e2e：建任务→播种失败断点→发「继续」→断言 resumed 事件/edit files[] 执行/断点消费/任务 completed/0 缺参） | ✅ 2026-11-14 本地 e2e PASS |
| TC-S16-04 | ✅ 单测：过程区连续报"工具执行失败: 缺少 path 参数"（生产 2026-11-14 23:00:59-23:06:56，session_1794668306070 共5次，第5次换 files[] 才成功）。**根因取证**：planning 原文（execution_nodes id4672/4788/4792/4796）显示模型把大 .vue 文件内容内联进一条参数 JSON，生成结构崩坏——参数 keys 变成代码碎片（name/component/props/…）、只剩尾部 operation/task_path、没有 path；解析器 _extract_json 把它当合法 dict 放行（planner.py:919-996）→执行必报缺 path。**深层原因**：SKILL.md 正文传参须知（含"单次批量≤4文件/≤6000字，超出会被输出上限截断成残缺JSON"的同款警告，file_operations/SKILL.md:98）从未进 prompt——平时只发名称+一句话+tags（progressive_loader.py:488-499），出错 JIT 也只给 frontmatter schema（无 files/edits、无批量规模）。**已修（2026-11-14 A+B 一起）**：A=frontmatter parameters 补 files/edits/paths/old_text/new_text/replace_all+新增 operation_targets 契约与 usage 调用须知，出错 JIT 注入"全量 schema+调用须知"（渐进第三级），三处规划 prompt 补"单次≤4文件/≤6000字"警告；B=_parse_planning_response 标 params_invalid 不放行 + progressive_loader.execute 执行前按 operation_targets 契约拦截（缺目标参数→结构化错误走 correction 回注 schema/须知），未声明契约的 skill 不拦 | tests/test_agent/test_planner_params_guard.py 6 例（坏参数标记+reason、正常/list/批量/注入键不误伤、loader.execute 拦截、hint 含批量参数+调用须知+≤4文件）+ tests/ 全量 188 passed | ✅ 2026-11-14 本地 188 passed |
| TC-S16-05 | ✅ 单测：sandbox 模型自造 shell 风格键（生产 2026-11-25 session_1795066602864：`{'command','workdir'}`、`{'exec','timeout'}` 两次执行前拦截 MISSING_PARAM 白烧轮次）。`_ensure_required_params` sandbox 分支：code/file 均缺时按值形态别名重写（路径→file、代码→code），猜不出形态保留原键走规划期契约拦截（省一次执行往返）；workdir 系杂键丢弃；猜中即删别名防 unknown-key 噪音 | tests/test_agent/test_sandbox_params_alias.py 7 例（snippet/path/bare-py 重写、shell 命令不误判、好参数不动、ensure+refresh 清 flag、helper 判据） | ✅ 2026-11-25 本地 16 passed |
| TC-S16-06 | ✅ 单测：执行期规划注入技能参数 schema（生产 2026-11-25 session_1795066602864：prompt 只发名称+一句话，模型给 sandbox 自造 command/workdir/exec 键，两次 MISSING_PARAM 拦截白烧）。`_execute_skill_schema_block` 每轮注入 execute 阶段技能紧凑键名行 + sandbox/file_operations 全量 frontmatter 段（渲染失败空串不阻塞）；活路径 plan_action_with_feedback 补 sandbox 全量段与 ✅/❌ 正误示例（file/code 二选一、禁 command/exec/workdir）；sandbox skill 缺参文案修正 file=运行而非写入；stage=plan 早期规划不注入（白名单契约） | tests/test_agent/test_planner_params_guard.py 新增 4 例（schema 块含 code/file、紧凑行、活路径模板含正误示例、plan 阶段不含 sandbox） | ✅ 2026-11-25 本地 331 passed |
| TC-S16-07 | ✅ 单测：完成总结待办错位谎报（生产 2026-11-25 session_1795066602864 16:34 汇总报"待办 1 扫描执行失败、后续工作尚未开展"——实际 todo 1/2 早已完成、测试文件全在）。根因=`_format_todos_results` 按位置 zip：断点恢复只执行 todo 3 时 results 仅 1 条，失败被扣到 todo 1 头上；且 summary 从结果外层取（真实在 result.result.summary）恒为空。修：按 todo_id 对齐（id 缺失退回标题匹配），本轮未跑到的待办回退自身 status（completed→此前轮次✅ / pending→本轮未执行 / failed→❌），降级总结同修 | tests/test_agent/test_components.py 新增 4 例（恢复不串位、全量按 id 对齐、pending 标未执行、降级总结 2/3 计数） | ✅ 2026-11-25 本地 346 passed |
| TC-S16-08 | ✅ 单测：write 全量覆盖已存在文件返回 note（生产 2026-11-25：模型 write 重写 app/extensions.py 把 db/csrf/migrate 导入冲掉，pytest 收集即 ImportError，观察者无从发现）。覆盖且内容有变→data.note 点名"全量覆盖 原 N 字节→新 M 字节"，新内容更短再加"确认已包含原有全部 import/定义"；首次创建无 note、同内容幂等重写无 note | tests/test_agent/test_file_operations.py::test_write_over_existing_file_returns_note | ✅ 2026-11-25 本地 346 passed |
| TC-S16-09 | ✅ 单测：测试失败数下降=实质进展追加轮次预算（P2，生产 2026-11-25 session_1795066602864 todo3：验证类待办"跑测试→修失败"不落盘新文件、缺失清单也不缩，两条既有进展都够不着，5 轮烧尽判失败）。`_extract_fail_count` 纯函数解析 pytest（"3 failed, 8 passed"、全绿"11 passed"→0）与 unittest（"FAILED (failures=3, errors=1)"→4）；errors 并入；守卫从紧——含 ModuleNotFoundError/traceback 的混合输出保守返回 None 绝不误判 0（错给 0 会把续命发给倒退轮次）；循环体内失败数 7→3 触发 +2 轮封顶 16 | tests/test_agent/test_fail_count_progress.py 6 例（pytest 混合/全绿/ unittest/无测试语义 None/源码钩子契约/封顶与不降不给逻辑） | ✅ 2026-11-25 本地 352 passed |
| TC-S16-10 | ✅ 单测：duplicate_read 跳过回注文件内容（P0，生产 2026-11-25 19:44 session_1795066602864：守卫前提"内容仍在上下文"被 ContextManager 折叠/掩码打破，模型原话"我实际上并没有看到 test_main.py 的完整内容"却被禁读，14 轮里 4 轮空转预算耗尽）。`_read_files_snapshot` 从 task_path 磁盘读当前内容（cap 3500 对齐上下文注册 4000 上限，超限截断+提示 search_files 续查；文件缺失回空串降级旧文案）；跳过反馈带 data.content 与正常 read 同通道进观察/上下文；行动指令契约保留 | tests/test_agent/test_p0_context_starvation.py 4 例（快照读取/缺失空串/超限截断/跳过反馈带 content） | ✅ 2026-11-25 本地 31 passed |
| TC-S16-11 | ✅ 单测：sandbox exit_N 带 stdout 尾部+观察按"程序已执行"反馈（P0，同现场：pytest 失败摘要"3 failed, 8 passed"全在 stdout，error 只拼 stderr 的 deprecation warning，观察快路径把"用例跑挂"误报成"工具故障: 调整参数重试"，模型白烧轮次重跑）。skill 层 error 拼 `--- stdout(尾部) ---`（2000 字符）；observe 快路径对 `exit_` 前缀改判"程序已执行但退出码非 0"+建议"按 stdout 失败清单修复后重跑、禁止调参重试"；结构类错误（缺参数）保持旧契约不回退 | tests/test_agent/test_p0_context_starvation.py 3 例（error 含 stdout/exit 反馈/结构错误旧契约） | ✅ 2026-11-25 本地 31 passed |
| TC-S16-12 | ✅ 单测：完成总结假未完成防线（生产 2026-11-26 session_1795066602864 CI 轮：todo 实际 ✅、ci.yml 已落盘，总结「未完成/受限」却写"结果描述中 pytest 执行步骤内容被截断，未能确认完整命令与参数配置"）。根因=`_format_todos_results` 结果摘要 `[:100]` 恰好切在 `python run_tests.py -v` 开头，总结 LLM 据实报告输入残缺；且 prompt 无硬约束把"缺首次 CI 数据"也写成未完成。修：截断放宽 100→600（观察 reason 约 200-300 字）+「未完成/受限」只准来自非 ✅ 待办/明确降级，节选截断与缺验证数据不算、全 ✅ 省略本节 | tests/test_agent/test_components.py 新增 2 例（长摘要 SENTINEL 不丢、prompt 硬规则在位） | ✅ 2026-11-26 本地 15 passed + golden --fast 420 passed |
| TC-S16-13 | ✅ 单测：dotfile 回注吞点 + search_files 单文件搜索（生产 2026-11-26 23:58 session_1795066602864 复测两连败）。因果链：`_read_files_snapshot` 用 `lstrip("./")`（按字符集剥离）把 `.github/workflows/ci.yml` 剥成 `github/...` → 回注空串误报"文件可能已移动/删除"并引导"用 search_files 核对" → 模型对文件路径调 search_files 被硬拒"路径是文件不是目录"，白烧两轮后才改走 sandbox 完成。修：①只剥 `./` 前缀（while startswith）；②search_files path 是文件时走单文件 grep（content/files 双目标，rel 相对任务根），re.error 兜底保留 | tests/test_agent/test_p0_context_starvation.py 1 例（`.github/...` 与 `./.env` 回注）+ test_search_files.py 3 例（单文件 content/0 命中/文件名匹配） | ✅ 2026-11-27 本地 44 passed + golden --fast 424 passed |
| TC-S16-14 | ✅ 单测：任务目录不生成 .github/.cache（用户反馈 2026-11-27：任务目录只放临时项目代码）。取证：`.cache/pip/http-v2` 是沙箱 HOME=任务目录导致 pip 缓存落盘（11-25 装依赖时生成）；`.github/workflows/ci.yml` 是模型在 CI 任务里写的交付物。修：①`_build_env` 缓存外置——PIP_CACHE_DIR/XDG_CACHE_HOME 指系统临时目录共享缓存、PYTEST_ADDOPTS 注入 `-p no:cacheprovider` 关 pytest 缓存（系统无代码依赖 lastfailed）；②`.cache` 进 fs denylist（存量隐藏）；③提示层引导：QUICK_TODOS 规则7 + THOUGHT 规则14——默认不把仓库/CI 基建与缓存目录当产出，用户点名要 CI 配置仍可写 | tests/test_agent/test_sandbox_execution.py 1 例（缓存外置/HOME 不变）+ test_thought_rules.py 1 例（双 prompt 规则在位可 format）+ test_hidden_entries `.cache` 隐藏 | ✅ 2026-11-27 本地 30 passed + golden --fast 426 passed |
| TC-S16-15 | ✅ 单测：熔断分桶+半开冷却（P0，生产 2026-11-25 session_1795066602864 首跑：sandbox 2 次假失败——`文件不存在: run_tests.py` 参数形态错 + `exit_1` 测试没过——攒满阈值，正确形状的 code 调用被 CONSECUTIVE_FAILURE 连拒 2 轮，pytest 从头到尾没跑成，用户随后 4 次"重新执行"；且计数是进程单例 reset() 无生产调用路径→焊死到重启）。修：①finish 分桶——豁免清单（config tool_fail_exempt_codes：MISSING_PARAM/INVALID_TYPE/PATH_ESCAPE/EXIT_NONZERO/AMBIGUOUS_SIDE_EFFECT）+ detail 文案兜底（`exit_` 前缀/`文件不存在`/`任务目录外的脚本`）不进计数；②达阈值开拒绝窗（tool_consecutive_fail_cooldown 默认 120s），冷却到期半开放行一次探测，探测失败刷新窗口、成功清零，cooldown<=0=旧行为永久；③sandbox 非零退出打 error_code=EXIT_NONZERO（进 TOOL_ERROR_CODES+error-codes.md §7+planner code_hints 专属修正策略：读输出改代码后重跑、禁换工具禁调参重试） | tests/test_agent/test_breaker_half_open.py 8 例（exit_N/文件不存在/豁免 code 不计数、真故障照常熔断、半开探测刷新与清零、cooldown=0 永久、reset 清窗、sandbox 真子进程打码） | ✅ 2026-12-09 本地 35 passed + golden --fast 434 passed |
| TC-S16-16 | ✅ 单测+真 LLM：think+plan 合并为单次 LLM 调用（THOUGHT_PROMPT 规则1-14 保留、收尾指令剥离、输出格式五行含"思考:"、思考行解析防污染动作正则、LLM 失败降级不变；真 LLM e2e 5 轮均 `think done (N chars, merged)`） | tests/test_agent/test_think_plan_merged.py + test_agent.py::test_execute_creates_flask_blog | ✅ 2026-12-09 本地 golden --fast 439 passed + 全量 440 passed（真 LLM 用例首跑偶发失败 1 次，随后两次单独/全量均绿） |
| TC-S16-17 | ✅ 单测+真 LLM 运行时取证：observe 确定性快路径（写类动作成功且输出≤observe_fast_max_chars=2000 且有产出声明 → 磁盘判定直填观察结果省一次 LLM observe；读类/超长/无声明/判不了一律返回 None 走原 LLM 兜底；磁盘基座与主闸 `_check_promised_files` 同源防判定分叉）。运行时证据：真实写任务日志 `observe 快路径直填 todo=1 action=file_operations completed=True` 命中 1 次、`observe done`（慢路径）=0 次、任务 1 轮 success=True，summary 标注"确定性检查，未走 LLM 观察" | tests/test_agent/test_observe_fast_path.py 9 例（快路径命中/读类跳过/超长跳过/无声明跳过/未承诺跳过/盘上无文件降级/慢路径兜底/返回形状与原格式一致） | ✅ 2026-12-10 本地针对性 9 passed + golden --fast 448 passed + 全量 449 passed + 真 LLM 写任务取证通过 |
| TC-S16-18 | ✅ 单测+真 LLM：读跳过观察确定性直填 + write后读回内容回注（生产 2026-12-10 task130 量化策略任务取证：9 轮里 4 轮"发起读→执行层跳过→LLM 观察把 skipped 编成'未完成'→下一轮再读"整轮空转（observation completed=false 逼出 2 次重复读 + 1 次重复写 backtest.py），28 节点 16 个废节点）。修：①`_fast_observe` 加 skipped 分支——`data.skipped` 存在即确定性判 completed=true（先于长度/动作类检查，超长回注也直填），承诺产出仍由主闸 `_check_promised_files` 按缺件清单兜底改判，切断"跳过→判未完成→再试"死循环；②read_after_write 跳过回注磁盘内容（对齐 duplicate_read 2026-11-25 P0 修法，"内容还在上下文"被 ContextManager 折叠证伪，不回注模型断粮重试读）；③THOUGHT 规则13 补"`skipped`=系统已接管该读，同文件禁止第 2 次 read，直接动手 write/edit" | tests/test_agent/test_observe_fast_path.py +2（跳过直填 completed=true/超长 content 仍直填）+ test_readback_guard.py +1（写后读回跳过且 data.content 含磁盘原文 `A = 42`） | ✅ 2026-12-10 本地针对性 44 passed + golden --fast 451 passed + 真 LLM e2e 1 passed（快路径命中1、merged think 正常） |
| TC-S16-19 | ✅ 单测：`verify_password` 不可识别 hash 守卫（2026-12-10 密码登录 500 排查）。根因：SSO 自动建号 `api/deps.py _provision_user` 写 `hashed_password='!'`（生产 5 账号里 3 个：anon/qi.yunhe/e2e_bot），passlib 对不可识别 hash 抛 `UnknownHashError` → 密码登录/改密码（services/user.py:63/70/92）/邮箱 token verify（auth.py:207）全部 500。修：`SecurityManager.verify_password` 加守卫——空/None/不可识别 hash 按"密码不匹配"返回 False（与"用户不存在"同表现，不泄露账号有无密码），bcrypt 主链路零变化；签名放宽 `str | None`。独立文件原因：test_auth.py 被 conftest `_SKIP_MODULES` 按文件名整文件跳过，守卫测试必须真跑 | tests：**test_api/test_security_guard.py 新建**（占位符/空/None/垃圾 hash 返回 False 不抛 + bcrypt 往返回归，4 例） | ✅ 2026-12-10 4 passed 真跑非 skip + golden --fast 455 passed + test_auth.py 恢复原状 11 skipped |
| TC-S16-20 | ✅ 邮箱验证码闭环（2026-12-10 阶段1-4）。单测 test_email_service.py 17例（生成/限频/状态机/SMTP mock/dev回显）；本地全链路冒烟 19/19：发码→429限频→错误码400→注册201→已注册400→登录→重置→防枚举同话术→重置200→新旧密码→码一次性作废→绑定发码/绑定成功→未登录401。表 email_verifications 由 create_all 建（alembic 011 仅历史记录：库表一直 create_all 管理、alembic_version 全空） | 单测+本地冒烟（dev echo） | ✅ |
| TC-S16-21 | ✅ 登出泄漏修复（2026-12-10）。单测 test_endpoint_auth_guard.py 6例；本地运行时 16/16：get-session/get-files/delete/status 匿名401、非本人404、本人200、admin200，read-file/download×2 匿名401，list本人200。前端 logout() 硬跳 location.href='/'。delete 参数名 task_id 实为 session_id（已核实 cleanup_session 按 sessions.session_id 删）；test_session_delete 两例补 _assert_session_owner patch（测级联不测鉴权） | 单测+本地运行时 | ✅ |
| TC-S16-22 | ✅ auth 域双后端切换（2026-12-10）。根因：mapUrl 只分流 agent/llm-key，auth 固定 /api→8008 AG(sqlite)，email-code 等新功能只在 8009 LG(PG) → 页面 404。执行：①迁移 AG sqlite qi.yunhe/admin 密码哈希+真邮箱 → LG PG（备份 app.db.bak_20261210 + users_bak_20261210.sql）；②LG SECRET_KEY 轮换（.env.bak_20261210_secret）旧 token 全失效；③framework.js mapUrl 加 isAuth 分流 /api/auth/*→/lg-api、logout 纯本地清理；④dist 备份 frontend_bak_20261210_154441。生产实测：login 200(access_token)、me 200(id=3/真邮箱)、email-code 200 真发信、password-reset 200 真发信+复测429、bind-email 401 鉴权、页面采集 5 请求全 /lg-api 全 200 零404、旧 token 401 | 生产 curl + Playwright 请求采集 | ✅ |
| TC-S16-23 | ✅ 单测：web 检索 except 返回类型修复（2026-12-19 修复计划 T1）。根因：`search/skill.py` 搜索引擎异常分支返回三元组 `(query, [], error)` 而成功路径返回 list → 调用方按 list 迭代解包出 4 元素/元素类型错，AttributeError 被上层吞成"web 检索降级"静默失效。修：except 统一返回 `[]` 与成功路径同型 | tests/test_agent/test_search.py 10 例（含 Bing 夹具 href 修复） | ✅ 2026-12-19 10 passed + golden 520 passed |
| TC-S16-24 | ✅ 单测：LLM 瞬态错误手写重试（2026-12-19 修复计划 T3）。根因：`llm/factory.py` 对 429/5xx/超时/断流无重试，一次网络抖动直接任务失败。修：新增 `_is_transient_llm_error()` 分类（raise...from 链识别）+ `_RETRY_DELAYS=(1.0,2.0)` 手写两段退避（不引入 tenacity 依赖）；非瞬态异常不重试 | tests/test_llm/test_transient_retry 17 例（瞬态重试成功/耗尽抛出/非瞬态直抛/夹具 cause 链） | ✅ 2026-12-19 17 passed + golden 520 passed |
| TC-S16-25 | ✅ 单测：LoopDetector 主链接线 + 两判据 bug（2026-12-19 修复计划 T4/A1）。根因：①`_detect_exact_loop` off-by-one（`match_count >= threshold` 应为 `+1`，3 次重复实际要 4 次才报）；②振荡判据死代码（A≠B 且 A==C 且 B==D 永假，从未触发）；③检测器类存在但 main_graph 从未调用=接线缺失。修：`state.py` 两判据修正 + `main_graph.py` 五处接线（plan/result history 按待办隔离、tool_call_history.append 后 detect → exit_reason="loop_detector"+loop_fallback、record_result 成功记 data/失败折 error 防互撞、收尾独立分支 iteration=loop_idx+1）；`app/eval/metrics.py` 注释同源对齐 | tests/test_agent/test_loop_detector.py 6 例（先红后绿：修前 2 failed） | ✅ 2026-12-19 6 passed + loop+eval 58 passed + golden 520 passed |
| TC-S16-26 | ✅ 单测：ToolGuard 规划期 stage 关卡（2026-12-19 修复计划 T5/B2）。根因：规划期（stage=plan）提名执行期技能无结构化拒绝，B2 文档：规划期无元数据 → begin() 降级 RISK_DENIED 语义错误。修：`guard.begin()` 加 stage 参数 + 1.5 阶段关卡（stage=plan 且 skill.stage∉{plan,both} 或 risk≠read → `STAGE_DENIED`，execute 期不受影响）；`progressive_loader.execute()` 透传 stage；补 §7 检查单登记（TOOL_ERROR_CODES + error-codes.md 表，主 agent 亲验时抓到子 agent 漏登记补齐；correction 分支按"如需"不加——denied 文案自带策略且规划期执行路径当前不存在，加分支=死代码） | tests/test_agent/test_guard_stage.py 8 例（规划期提名执行期技能拒绝/execute 期放行/透传/向后兼容） | ✅ 2026-12-19 8+10 passed + golden 555 passed |
| TC-S16-27 | ✅ 单测：reranker filter_by_threshold 语义修复（2026-12-19 修复计划 T12/B7）。根因：`experience/reranker.py:80` threshold 是 0~1 分数阈值却拿 `success_count`（次数）比较，`1 >= 0.3` 恒真 → 过滤器形同虚设全放行。修：与 `_calculate_score` 同口径比分数，`filter_by_threshold` 增 query/context 可选参对齐打分输入 | tests/test_agent/test_experience_reranker.py 4 例（先红后绿：修前 4 failed） | ✅ 2026-12-19 4 passed + golden 555 passed |
| TC-S16-28 | ✅ 单测：app.log 落点双根因修复（2026-12-19 修复计划 T14/C5）。根因：①`utils/logger.py` 相对路径 `../logs/app.log` 随 cwd 漂移写到别处；②`logger.configure(handlers=[])` 清空 loguru 全部 sink → app.log 哪都不写（9/24 起 0 字节实证）。修：新增 `_resolve_log_path`（相对路径锚定 PROJECT_ROOT、绝对透传）+ 删 `handlers=[]`；docker 卷挂载场景建议 `.env` 设 `LOG_FILE_PATH=/app/logs/app.log`（遗留决策项） | tests/test_utils/test_logger.py 4 例（落点锚定/绝对路径透传/sink 不被清） | ✅ 2026-12-19 4 passed + golden 555 passed |
| TC-S16-29 | ✅ 单测：tasks/ 孤儿目录启动清扫（2026-12-19 修复计划 T13/C1）。根因：任务目录只增不减（code_audit 实测 505 条），无回收机制。修：`session_cleanup.sweep_orphan_tasks_dirs()`——>7 天且无 SessionContext 引用 → 移 `tasks/_trash`（只移不删，口径与 collect_session_task_dirs 一致，共享目录跳过）；接线 `db/session.py` init_db 内 lazy import 防循环导入、失败不阻塞启动 | tests/test_agent/test_session_cleanup.py 扩至 24 例（孤儿/在用/共享三例族，先红后绿：实现前 9 failed） | ✅ 2026-12-19 24 passed + golden 555 passed |
| TC-S16-30 | ✅ 单测：经验库 B3-P0 接线（2026-12-19 修复计划 T15）。根因：planner `_retrieve_similar_experiences` TODO 断区=经验库有码无链。修：①恢复调用（store_factory → search(query, top_k=2)，try/except 全包失败降级 None 不阻塞规划）；②`PgExperienceStore` ILIKE 关键词检索零 LLM（**铁律：禁 LLM 逐条打分**，测试 monkeypatch LLMFactory.chat 抛异常仍命中为证）；③`recorder.record_task_experience` 成功收尾幂等落 1 条（同 task/同摘要只加 success_count，落点在 complete 事件**之前**遵守终态事件顺序铁律，`_rounds_capped` 半成品不落）；④PG 不可用降级 MemoryExperienceStore | tests/test_agent/test_experience_wiring.py 11 例（写→查→命中/幂等 3/降级 3/禁 LLM/ILIKE SQL 断言，先红后绿：红基线 3 failed+8 errors） | ✅ 2026-12-19 11 passed + golden 555 passed |
| TC-S16-31 | ✅ 死代码群删除+依赖清理+文档对账（2026-12-19 修复计划 T6/T7/T9/T10/T11 合并记录）。T6/B4+C2：删 7 文件（nodes/replanner、nodes/executor、graphs/safety_graph、graphs/dynamic_subgraph、api/middleware/request_middleware、security/sandbox/*）+ patch 级删（main_graph Replanner/Executor/DynamicSubgraph 导入与死方法、planner plan_action+PLANNING_PROMPT、guard check_output/check_skill、NOTICE 等），grep 归零；T7/C3：pyproject 删 langgraph/langchain 系 4 项死依赖（app/tests/scripts 零 import 实测，tenacity 保留）；T11/B5：PgSaverStore 既死又坏（零实例化+3 个 API 级错误）→ 删类、配置标"仅 memory"；T9/A2：SSE 事件 17 种逐发点核对文档对齐（api-spec 漏 checkpoint_error、双 complete/非终态 error 补注，沉淀 docs/reference/sse-events.md）；T10/A3：文档数字 11 处勘误（9→11 迁移、15 场景 68 用例→17/130、29 种 SSE→17、CLAUDE.md/CONTEXT_MANAGER_PLAN.md 失效引用删除） | grep 归零 + compileall + import app.main 冒烟 + code_audit P0=0 + golden 555 passed | ✅ 2026-12-19 |

## S17 界面过程区展示（折叠行表头/摘要不重复、失败才露根因）

| 编号 | 用例：做什么 → 预期 | 自动化 | 状态 |
|---|---|---|---|
| TC-S17-01 | 折叠动作行表头"读取文件"+摘要只带对象（posts.py），不同格再写一遍"读取文件"；思考/计划/完成行摘要留空 | 前端无测试框架 → build 后人工目视 StepItem 折叠行 | 🟡 |
| TC-S17-02 | 一次出错回复只渲染 1 张 AI 助手框：终态 error 事件与断流合成 error 两条路径均 `.process-card===1`、卡头「出错」徽标、错误文本在框内步骤、无独立 `.error-bubble`；实现=emitRunError 单卡漏斗（runErrorEmitted 防双发）+ agent.js 终态 error/超时只走 onError 单路径 + live 卡身份失效回扫 findLiveCard | AiAgent_front/pw_error_single_card.mjs（mock SSE，本地 9/9 PASS + 截图 shot_error_single_card.png） | ✅ 2026-11-25 |
| TC-S17-03 | 任务结束后执行过程默认折叠为一行「执行过程 · N 步」：结束后自动收起（isRunning true→false 触发）、折叠态仅剩结果步骤（完成终稿/出错信息）+ 执行计划收起、点行展开/收起全过程、历史消息加载即折叠、执行中不显示折叠行（过程实时可见） | AiAgent_front/pw_collapse_after_run.mjs（mock SSE+历史回放，本地 12/12 PASS + 截图 shot_collapse_after_run.png；生产 6/6 中①段） | ✅ 2026-11-25 |
| TC-S17-04 | 文件树深层级横向滚动：全部展开后 wrapper `scrollWidth > clientWidth` 出横向滚动条（6px 同纵向规格），滚到深层文件名大部分进入可视区且文本完整不截断；浅树（未超宽）不出横向滚动条（width: max-content + min-width: 100% 按需出现） | AiAgent_front/pw_tree_hscroll.mjs（mock get-session 深树，本地 5/5 PASS + 截图 shot_tree_hscroll.png；生产 6/6 中②段） | ✅ 2026-11-25 |
| TC-S17-05 | 单卡化：一轮对话只有 1 张 AI 助手卡片存结论，过程（思考/计划/工具/观察）去卡片壳直接显示在结论卡上方。来源：实时本是单卡，回放时后端 _load_db_messages 把过程与正文拆两条消息 → 两张卡。实现=ProcessCard 内部拆区：process-plain（无边框，执行中轻量标识行、结束后折叠一行）+ process-card（唯一结论卡，complete 终稿/error 步骤，徽标兼容历史正文卡）；step-toggle 保留原始 index | AiAgent_front/pw_single_card_layout.mjs（实时+回放双场景，本地 12/12 PASS + 截图 shot_single_card_live/history.png；生产 8/8 PASS） | ✅ 2026-11-26 |

---

## 怎么手动追加用例（开发者）

1. 在对应场景表里加一行：`TC-场景-下一个序号 | 人话描述（做什么→预期） | 自动化函数名或"待补" | ✅/🟡/✍️`
2. 自动化：在对应 `tests/test_*.py` 写同名测试函数（命名对上表里的函数名）
3. 跑 `.venv/bin/python run_golden.py` 全绿才算进集；手动/冒烟用例在"状态"列标 🟡 并写清跑法
4. 发现线上 bug：先补一条能复现它的用例（红）→ 再修（绿）——用例永久留在集里
