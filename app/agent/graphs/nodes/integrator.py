"""
结果整合节点
"""

import logging
from typing import TYPE_CHECKING, Any

from app.agent.graphs.nodes.llm_chat_mixin import LLMChatMixin

if TYPE_CHECKING:
    from app.agent.graphs.main_graph import AgentState

logger = logging.getLogger(__name__)

# 完成总结 Prompt
COMPLETION_SUMMARY_PROMPT = """你是任务执行总结专家。请为以下任务执行生成完成总结。

## 用户任务
{task}

## 待办执行结果
{results}

## 输出要求
直接输出面向用户的最终内容本身：与任务相关的关键信息/结果要点 + 针对用户提问的总结分析，
写成自然流畅的正文（可用列表分点）。不要写过程汇报式分节——不输出「实现内容」「执行效果」
「优化建议」这类标题，也不要以套话复述任务执行过程。

若任务是联网咨询/新闻检索：正文必须是**已知信息综述**——把「检索到的网页」原文里与事件相关的
关键事实（人名、时间、地点、事件进展、数据）具体写出，并按引用要求标注 [n] 来源序号；
禁止写「公开报道信息较为有限」这类空话（除非网页条目里确实没有任何与事件相关的内容），
也禁止建议用户换个检索词重查。

没有对应内容的节可以省略，**「建议下一步」除外，必须输出，放在正文最后**：

### 建议下一步（必须输出，放最后）
- 基于当前任务，推荐 2-3 个合理的后续操作
- 用简洁的语言描述
- 禁止建议"换检索词/换个说法重新搜索"这类重试检索的建议——检索已由系统自动多路改写并筛选，直接基于已有结果给内容层面的建议（如深入某个方向、关注某条线索）

### 未完成/受限（如有）
- 只依据「状态」非 ✅ 的待办，或执行中明确的降级/取消/失败来写
- 「结果」字段是执行摘要的节选：不要把节选被截断、缺少额外验证数据
  （如未实际运行 CI、未做性能测试）当作未完成
- 所有待办均为 ✅ 时省略本节
- 没有则省略本节，不要编造

### 引用要求（仅当提供了「网页检索来源」时）
- 正文内容若来自下列来源，在对应句子末尾标注 [1]、[2]（序号对应该来源）
- 只在确实引用了该来源信息时才标注；未引用的序号不要出现
- 禁止编造来源列表中没有的序号

请生成总结："""


class Integrator(LLMChatMixin):
    """结果整合器"""

    def __init__(self):
        self._llm_factory = None
        self._task_id: str | None = None

    def set_task_id(self, task_id: str) -> None:
        """设置任务 ID，用于可取消的 LLM 调用"""
        self._task_id = task_id

    @property
    def llm_factory(self):
        """延迟初始化 LLM 工厂"""
        if self._llm_factory is None:
            from app.agent.llm.factory import LLMFactory
            self._llm_factory = LLMFactory.get_instance()
        return self._llm_factory

    async def integrate(self, state: "AgentState") -> str:
        """
        整合执行结果，生成最终响应

        将多个子任务的结果整合为一个连贯的响应。
        """
        results = state.results
        if not results:
            return "任务已完成，但没有返回结果。"

        if len(results) == 1:
            return self._format_single_result(results[0])

        return self._format_multiple_results(results)

    def _format_single_result(self, result: Any) -> str:
        if isinstance(result, dict):
            c = result.get("content")
            if c:
                return str(c)
            # content 缺失/None：退回执行摘要，绝不返回字面 "None"
            inner = result.get("result")
            if isinstance(inner, dict) and inner.get("summary"):
                return str(inner["summary"])
            if "content" in result:
                return str(result)
            return str(result)
        return str(result)

    def _format_multiple_results(self, results: list[Any]) -> str:
        parts = []
        for i, result in enumerate(results, 1):
            if isinstance(result, dict):
                content = result.get("content", result.get("output", str(result)))
            else:
                content = str(result)
            parts.append(f"步骤 {i}: {content}")

        return "\n\n".join(parts)

    async def summarize(self, results: list[Any], task: str) -> str:
        """
        对结果进行摘要

        将大量结果压缩为简洁的摘要。
        """
        if not results:
            return "无结果"

        if len(results) <= 3:
            from app.agent.graphs.main_graph import AgentState
            return await self.integrate(AgentState(messages=[], task=task, results=results))

        summary_parts = []
        for i, result in enumerate(results[:3], 1):
            if isinstance(result, dict):
                content = result.get("content", str(result))
            else:
                content = str(result)
            summary_parts.append(f"结果 {i}: {content[:200]}")

        return "\n\n".join(summary_parts) + f"\n\n... 共 {len(results)} 个结果"

    async def generate_completion_summary(
        self,
        task: str,
        todos: list[dict[str, Any]],
        results: list[dict[str, Any]],
        sources: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """
        生成任务完成总结

        Args:
            task: 用户原始任务
            todos: 待办列表
            results: 执行结果
            sources: 网页检索来源 [{title, url}]，有值时提示词要求正文按 [n] 标注引用

        Returns:
            总结字典 {summary, suggestions, sources}
        """
        logger.info("[Integrator] 生成完成总结")

        # 格式化结果
        results_str = self._format_todos_results(todos, results)

        # 网页检索来源块（无来源时为空串，提示词里"引用要求"节自然不生效）
        sources = [s for s in (sources or [])
                   if isinstance(s, dict) and str(s.get("url") or "").startswith(("http://", "https://"))]
        sources_block = ""
        if sources:
            sources_block = "\n## 网页检索来源（正文引用时标注对应序号）\n" + "\n".join(
                f"[{i}] {s.get('title') or s.get('url')} — {s.get('url')}"
                for i, s in enumerate(sources, 1)
            ) + "\n"

        # 尝试使用 LLM 生成总结（llm_factory property 惰性初始化；
        # 此前守卫误写成 self._llm_factory 字段恒 None → LLM 路径从未执行）
        try:
            prompt = COMPLETION_SUMMARY_PROMPT.format(
                task=task,
                results=results_str
            )
            if sources_block:
                # 来源块插在"请生成总结"之前，让 LLM 看到序号↔URL 映射
                prompt = prompt.replace(
                    "请生成总结：",
                    sources_block + "\n请生成总结：", 1,
                )

            response = await self._llm_chat(
                messages=[{"role": "user", "content": prompt}],
                model=None,
                strategy="quality",
                temperature=0.3,
                max_tokens=1000,
            )

            summary = response.content.strip()
            suggestions = self._extract_suggestions(summary)
            # 临时诊断（2026-11-12）：生产 LLM 连续未产出建议段
            logger.warning(
                f"[Integrator][SUG-DIAG] raw_len={len(summary)} "
                f"has_marker={'建议下一步' in summary} n_sug={len(suggestions)} "
                f"head={summary[:60]!r}"
            )
            # 建议只由按钮区（suggestions）承载：正文剥离该段，
            # 避免实时/历史回放中正文列表与按钮区重复显示（2026-11-12）
            summary = self._strip_suggestions_section(summary)

            return {
                "summary": summary,
                "suggestions": suggestions,
                "success": True,
                "sources": sources,
            }
        except Exception as e:
            logger.warning(f"[Integrator] LLM 总结生成失败: {e}")

        # 降级：生成简单总结
        return self._generate_simple_summary(task, todos, results, sources=sources)

    @staticmethod
    def _match_result(
        todo: dict[str, Any],
        results: list[dict[str, Any]],
        results_by_id: dict[str, dict[str, Any]],
    ) -> dict[str, Any] | None:
        """按 todo_id 对齐本轮结果（id 缺失/类型不一时退回标题匹配）。"""
        tid = todo.get("id")
        if tid is not None:
            hit = results_by_id.get(str(tid))
            if hit is not None:
                return hit
        title = str(todo.get("title") or "").strip()
        if title:
            for r in results:
                if str(r.get("todo_title") or "").strip() == title:
                    return r
        return None

    @staticmethod
    def _todo_status_line(
        todo: dict[str, Any],
        result: dict[str, Any] | None,
    ) -> tuple[str, str]:
        """返回 (状态行, 结果摘要)。

        - 本轮有结果 → 以结果 success 为准；
        - 本轮没跑到的待办（断点恢复时 results 只含本轮执行项）→ 回退
          待办自身 status，绝不能按位置 zip 把别的待办的失败扣到它头上
          （2026-11-25 生产：恢复执行只跑了 todo 3，汇总却报"待办 1 扫描
          执行失败"，LLM 据此编出"后续工作尚未开展"）。
        """
        if result is not None:
            success = result.get("success", False)
            # summary 嵌在 result.result 下（all_results 条目结构），外层没有
            nested = result.get("result")
            summary = ""
            if isinstance(nested, dict):
                summary = str(nested.get("summary") or "")
            summary = summary or str(result.get("summary") or "")
            status = "✅ 完成" if success else "❌ 失败"
            return status, summary

        st = str(todo.get("status") or "").lower()
        if st in ("completed", "complete", "done", "success"):
            return "✅ 完成（此前轮次）", ""
        if st in ("failed", "fail", "error"):
            return "❌ 失败", ""
        # pending/in_progress：本轮未执行（轮次上限截断等），如实标注
        return "⏭️ 本轮未执行", ""

    def _format_todos_results(
        self,
        todos: list[dict[str, Any]],
        results: list[dict[str, Any]]
    ) -> str:
        """格式化待办和结果（按 todo_id 对齐，禁止按位置 zip）。"""
        results_by_id: dict[str, dict[str, Any]] = {}
        for r in results:
            tid = r.get("todo_id")
            if tid is not None:
                results_by_id[str(tid)] = r

        parts = []
        for i, todo in enumerate(todos, 1):
            title = todo.get("title", f"待办 {i}")
            result = self._match_result(todo, results, results_by_id)
            status, summary = self._todo_status_line(todo, result)

            parts.append(f"待办 {i}: {title}")
            parts.append(f"  状态: {status}")
            if summary:
                # 600 足够容纳观察 reason 全文（约 200-300 字）；旧值 100 会把
                # 结果切在句子中间，总结 LLM 据实写出"结果描述被截断"的假未完成
                # （2026-11-26 生产 session_1795066602864 CI 轮）
                parts.append(f"  结果: {summary[:600]}")
            # search 类：把检索到的网页条目（title+snippet）原样带给总结，
            # 否则综述只有执行摘要、没有网页原文，只能写出"公开报道信息
            # 较为有限"这类无米之炊（2026-12-12 任务139 用户反馈）
            _nested = result.get("result") if isinstance(result, dict) else None
            _data = _nested.get("data") if isinstance(_nested, dict) else None
            _web = _data.get("results") if isinstance(_data, dict) else None
            if isinstance(_web, list) and _web:
                parts.append("  检索到的网页（综述须基于以下原文）:")
                for _i, _x in enumerate(_web[:15], 1):
                    if isinstance(_x, dict):
                        _t = str(_x.get("title") or "").strip()
                        _s = str(_x.get("snippet") or "").strip()[:150]
                        if _t:
                            parts.append(f"  [{_i}] {_t} | {_s}")

        return "\n".join(parts)

    @staticmethod
    def _extract_suggestions(summary: str) -> list[str]:
        """从总结中提取建议（容忍 `-`/`*`/`1.`/`1、` 四种列表行）。

        2026-11-12：建议段已移到正文最前——改为取 marker 后、下一个 `###`
        标题前的段落（旧 split[-1] 会把其后的正文行误当建议）。
        """
        suggestions = []

        marker_idx = summary.find("建议下一步")
        if marker_idx != -1:
            section = summary[marker_idx + len("建议下一步"):]
            nxt = section.find("\n#")
            if nxt != -1:
                section = section[:nxt]
            for line in section.split("\n"):
                line = line.strip()
                if not line:
                    continue
                if line.startswith(("-", "*")):
                    suggestion = line.lstrip("-* ").strip()
                elif len(line) > 2 and line[0].isdigit() and line[1] in ".、)）":
                    suggestion = line[1:].strip(" .、)）").strip()
                else:
                    continue
                if suggestion and len(suggestion) > 5:
                    suggestions.append(suggestion)

        return suggestions[:3]  # 最多3条

    @staticmethod
    def _strip_suggestions_section(summary: str) -> str:
        """从正文剥离「建议下一步」整段（建议只由按钮区 suggestions 承载）。"""
        marker = "建议下一步"
        idx = summary.find(marker)
        if idx == -1:
            return summary
        head = summary[:idx].rstrip().removesuffix("###").rstrip()
        head = head.rstrip("📌：: ").rstrip()  # 兼容旧拼接形态（📌 在 marker 前）
        tail = summary[idx:]
        nxt = tail.find("\n#", 1)  # 下一个标题（#/##/###）即该段结束
        if nxt != -1:
            rest = tail[nxt:].lstrip()
            return f"{head}\n\n{rest}".strip() if head else rest
        return head

    def _generate_simple_summary(
        self,
        task: str,
        todos: list[dict[str, Any]],
        results: list[dict[str, Any]],
        sources: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """生成简单的总结（降级方案）"""
        # 按 todo_id 对齐（与 _format_todos_results 同因：恢复执行时
        # results 只含本轮待办，位置 zip 会把失败错记到未执行的待办头上）
        results_by_id: dict[str, dict[str, Any]] = {}
        for r in results:
            tid = r.get("todo_id")
            if tid is not None:
                results_by_id[str(tid)] = r

        lines = []
        completed = 0
        for todo in todos:
            title = todo.get("title", "")
            result = self._match_result(todo, results, results_by_id)
            status_text, _ = self._todo_status_line(todo, result)
            if status_text.startswith("✅"):
                completed += 1
            mark = "✅" if status_text.startswith("✅") else (
                "❌" if status_text.startswith("❌") else "⏭"
            )
            lines.append(f"{mark} {title}")
        total = len(todos)

        # 生成总结
        summary = "✅ 任务完成\n\n"
        summary += f"已完成 {completed}/{total} 个待办事项。\n\n"
        summary += "\n".join(lines) + "\n"

        # 降级建议：宁缺毋滥——不编造与任务无关的通用建议（用户宗旨：简洁、不给废话）
        suggestions = []

        return {
            "summary": summary,
            "suggestions": suggestions,
            "success": completed == total,
            "sources": sources or [],
        }
