# Eval —— Agent 任务级质量门禁（LLM-as-the-judge）

对 LangGraph 后端的 agent 执行做**离线评测**：客观指标硬阈值 + LLM rubric 评审，
两层合并给出「达标 / 不达标 / 是否可继续优化」。

> 定位：本评测是**任务级质量门禁**；`run_golden.py` 黄金集是**函数级回归门禁**。
> 两者并列，互不替代。仅覆盖 LangGraph 后端（AutoGen 不在范围）。

## 快速开始

```bash
cd AiAgent_backend_langgraph

# 硬阈值快验（无 LLM，秒级）
.venv/bin/python run_eval.py --cases evals/cases/smoke.yaml --no-judge

# 全管线（硬阈值 + judge rubric + 合并判定）
.venv/bin/python run_eval.py --cases evals/cases/smoke.yaml -v

# CI 门禁：judge 必须成功，任一 fail 退出码 1
.venv/bin/python run_eval.py --cases evals/cases/ci.yaml --require-judge

# 单条历史 session 调试（打印指标 JSON）
.venv/bin/python run_eval.py --session-id <session_id>

# run 模式：主动跑新任务再评测（需 :8000 执行后端 + :8001 auth 域）
export EVAL_USERNAME=... EVAL_PASSWORD=...        # 或 --token <jwt>
.venv/bin/python run_eval.py --cases evals/cases/smoke.yaml --mode run \
    --base-url http://127.0.0.1:8000
```

退出码：`0` 全部通过 ｜ `1` 存在 fail ｜ `2` 配置/case 解析错误。

## 判定模型

```
客观指标（execution_nodes + logs/runs/*.jsonl + tasks/action_journal）
        │
        ├─ 硬阈值 evaluate_hard ──→ hard.pass + violations[] + soft warnings[]
        │
        └─ trace 摘要 build_trace_digest ──→ LLM judge（5 维 rubric，1–5 分）
                                                ↓
                                     merge_verdict 两层合并
                                                ↓
              verdict: pass / fail / pass_unverified
              optimizable: 是否还有优化空间 + optimization_suggestions[]
```

- **达标** = `verdict.status == "pass"`
- **不达标** = `fail`（先修 `reasons` 再复测）
- **可继续优化** = `verdict.optimizable`，具体见 judge 的 `optimization_suggestions`

### rubric 5 维度

`plan_quality` 计划合理性 ｜ `step_efficiency` 步骤冗余 ｜ `tool_selection` 工具选择
｜ `result_completeness` 结果完整性 ｜ `error_recovery` 失败恢复

均分 ≥ `rubric.min_avg`（默认 3.0）且无 high issue → rubric 通过。

## 文件结构

```
evals/
├── thresholds.default.yaml     # 默认硬阈值（local 覆盖：thresholds.local.yaml）
├── cases/
│   ├── smoke.yaml              # 冒烟任务集（replay 历史 session）
│   └── ci.yaml                 # CI 门禁子集（--require-judge）
├── cache/judge/                # judge 结果缓存（gitignore，trace 不变不重打）
└── reports/                    # eval_{ts}.json/.md + latest.*（gitignore）
```

代码在 `app/eval/`：`collectors/`（DB+JSONL 只读采集）→ `metrics.py`（M1–M18 纯函数）
→ `thresholds.py`（硬阈值）→ `judge/`（prompt/client/cache）→ `merge.py`（合并）
→ `aggregate.py` + `report.py`（JSON/MD 同源渲染）→ `pipeline.py`（编排）。

## 维护规则

1. **先补 case 再改**（对齐黄金集铁律）：改图/提示词导致行为变化 →
   先往 `evals/cases/*.yaml` 加一条 case，再动手改，改完全绿才算完。
2. **阈值调整**：改 `thresholds.default.yaml` 需在 commit message 说明依据；
   个别历史 session 数据特殊 → 在 case 内 `thresholds:` 局部覆盖，不动全局。
3. **case 溯源**：`source:` 字段回链 `tests/TESTCASES.md` 编号（不自动解析，两边各自演进）。
4. **judge 稳定性**：`temperature=0` + trace 哈希缓存 + prompt 版本号
   （`app/eval/judge/prompt.py::PROMPT_VERSION`，改 prompt 时 +1 使缓存失效）。
5. **成本**：`--no-judge` 快验；`--max-judge N` 限量；结果缓存自动命中。

## 数据来源与缺口

| 数据 | 来源 | 缺口 |
|---|---|---|
| 步骤/动作/参数/结果 | DB `execution_nodes` | todos 不落库（用 is_final + judge 补） |
| token/成本/LLM 延迟 | `logs/runs/*.jsonl` llm_call | JSONL 被清 → `incomplete_data=true` 跳过对应阈值 |
| 工具成败/耗时/守卫拒绝 | JSONL tool_call / guard_deny | — |
| 循环/重复 | 离线复刻 LoopDetector 语义 | 与运行时判定有偏差，阈值留裕度 |
| 任务状态/耗时 | DB `tasks` | — |
| journal 异常 | DB `action_journal` | — |
