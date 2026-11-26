"""离线评测子包（LLM-as-the-judge，2026-11-26）。

只读采集 DB（execution_nodes/tasks/action_journal）与 JSONL（logs/runs/），
经硬阈值 + LLM rubric 两层判定，产出 JSON/Markdown 报告。
执行链路零改动：本包不被 app/agent、app/api 引用，仅 run_eval.py 入口导入。
"""
