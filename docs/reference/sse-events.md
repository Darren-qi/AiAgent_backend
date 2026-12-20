# SSE 事件流核对清单（17 种）— 与代码逐发点对齐

> 核对日期：2026-12-19。逐发点核对自 `app/api/v1/endpoints/agent.py`（1266 行）与
> `app/agent/graphs/main_graph.py`（3000 行）实际代码，非文档抄写。
> 事件格式 `event: {name}\ndata: {json}\n\n`（agent.py:380）；出口统一
> `output_guard.mask_server_paths_deep` 剥服务端绝对路径（DB 落库存原文）。
> 计数口径：框架级 5 + on_step 独有 12 = **17 种**（`error`/`complete` 两通道共用名，不重复计）。
> 行号为核对当日快照，代码变动后以函数名定位。

## 1. 框架级 5 种（endpoints/agent.py 直发）

| # | 事件 | data 字段 | 发点 | 备注 |
|---|---|---|---|---|
| 1 | `start` | `task_id`, `task_path` | agent.py:384 | ⚠️ `task_id` 装的是 session_id |
| 2 | `heartbeat` | `timestamp` | agent.py:525 | 30s 间隔（`heartbeat_interval=30`）；timestamp 是 asyncio 事件循环单调时钟（float），不是 epoch |
| 3 | `stopped` | `message` | agent.py:485 / 530 | 485 = "任务已被终止"（CancelledError：断连/abort）；530 = "任务已被用户中断"（心跳巡检发现任务已不在跑） |
| 4 | `error` | `message` | agent.py:253 / 491 | 253 = 输入守卫拒绝（流只发这一条即结束）；491 = `_real_execute_task` 异常（message 过 `mask_server_paths`） |
| 5 | `complete` | 完整结果 dict | agent.py:467 | 形状 = `_format_response`：`success` `result` `error` `intent` `intents` `confidence` `plan` `steps_executed` `routing_mode`（+ `execution_stats`: iterations/max_iterations/failed_steps/termination_reason）；失败路径 `_format_error`：`success=false` `result=null` `error` …无 execution_stats |

## 2. on_step 独有 12 种（agent.py:352–381 原样转发 `event: {step_type}`）

| # | 事件 | data 字段 | 发点（main_graph.py） | 备注 |
|---|---|---|---|---|
| 6 | `planning` | ① `{status}` ② `{content, action, todo_id}` | 876 / 1869 | 两种形状：① 任务开始标记（status="开始执行任务"）② 每步计划 |
| 7 | `resumed` | `message`, `current_index` | 971 | 断点恢复时发 |
| 8 | `todos` | `todos: [...]` | 975 / 993 / 1004 | 3 个发点（恢复/新建/降级默认）；1300 行是注释不是发点 |
| 9 | `todo_start` | `todo: {id, title, total, current}` | 1339 | |
| 10 | `todo_complete` | `todo: {id, title, status, success}` | 1416 / 2927 | 2927 为直答收尾路径 |
| 11 | `thought` | `content`, `todo_id` | 1817 | |
| 12 | `next_moves` | `action`, `params`, `todo_id` | 1970 | |
| 13 | `observation` | ① `{content, success, tool_success, progress, web_count, todo_id}` ② `{status: "skipped", content, todo_id}` | 2290 / 1915 | 两种形状：① 常规观察 ② 咨询类任务跳过写文件的引导观察 |
| 14 | `project_tree` | `project_name`, `task_path`, `files`, `file_tree` | 2384 / 2876 | 2876 为收尾兜底全量树（`files: []`，空树不推） |
| 15 | `final_summary` | ① `{summary, suggestions, success, sources}` ② `{summary, suggestions, success}` | 1088 / 2934 | 2934 直答路径无 `sources`；sources 供前端渲染 [n] 角标链接 |
| 16 | `context_usage` | ① `{used, max, ratio, compress_count, cc_ver: 3, step, billed_in, billed_out, billed_cost, last_in}` ② 同 ① 去 `cc_ver`、加 `used_est` | 1219 / 1773 | 两种形状：① turn 收尾 ② 每步实时；billed_* 为会话累计计费 |
| 17 | `checkpoint_error` | `reason`, `count`, `detail`, `session_id` | 560 | `reason ∈ {save_failed, version_conflict}`（execution_state.py:390/407）；`count` = 本轮第几次失败；每轮最多 3 条。触发链：save_state 失败 → `on_checkpoint_error` 回调（main_graph.py:545 接线）→ `_report_checkpoint_error` |

## 3. 双通道共用名（2 种，已计入上表框架级）

| 事件 | 图内 on_step 形态 | 发点（main_graph.py） | 备注 |
|---|---|---|---|
| `error` | ① `{message}` ② `{content, todo_id, error_code}` ③ `{content, todo_id}` | 937 / 1057 / 1125 / 1171（①）；1933 坏计划拦截（②）；1946 重复调用 / 1963 LoopDetector（③） | 共 7 个发点。⚠️ 图内 error **非终态**：`execute()` 吞异常返回 `success=false` 后，端点仍会推一条 `complete`（success=false）收尾 |
| `complete` | `{result}` | 1148 / 2936 | ⚠️ 正常完成时流里会先后出现 **两条** `complete`：先图内透传 `{"result": …}`，后端点终态完整结果 dict（agent.py:467）。前端以第二条为终态 |

## 4. 铁律

- **先落库、再推终态事件**（complete/error/stopped 之前必须完成 DB 回写）。
- 终态事件（端点侧 complete / error / stopped）每流一次；断连/abort 只发 `stopped`，不补 `complete`。
- 图内一切对外可见状态只经 `on_step(step_type, data)` 发出，节点不拼 SSE 字符串。
