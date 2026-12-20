"""Search Skill - 信息搜索技能

两档引擎：
- web（默认）：抓取必应搜索结果页，解析真实标题/URL/摘要（无密钥、免费）。
  必应不可达或解析失败时自动降级到 llm 档。
- llm：让 LLM 凭知识给出参考结果（联网不可用时的兜底，URL 可能不准确）。
"""

import asyncio
import base64
import json
import logging
import re
from datetime import datetime
from html import unescape
from urllib.parse import parse_qs, urlparse

import httpx

from app.agent.llm.factory import LLMFactory
from app.agent.skills.core.base_skill import BaseSkill, SkillResult

logger = logging.getLogger(__name__)

_BING_URL = "https://cn.bing.com/search"
_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def _strip_tags(html: str) -> str:
    """去 HTML 标签 + 实体反转 + 压缩空白。"""
    text = re.sub(r"<[^>]+>", "", html)
    text = unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _decode_bing_url(url: str) -> str:
    """必应跳转链接（/ck/a?...&u=a1<base64>）还原为真实 URL。"""
    if "bing.com/ck/a" not in url:
        return url
    try:
        u = parse_qs(urlparse(url).query).get("u", [""])[0]
        if u.startswith("a1"):
            padded = u[2:] + "=" * (-len(u[2:]) % 4)
            return base64.urlsafe_b64decode(padded).decode("utf-8", errors="ignore")
    except Exception:
        pass
    return url


def parse_bing_results(html: str, limit: int) -> list:
    """从必应结果页 HTML 解析出 [{title, url, snippet}]。

    结构：<li class="b_algo"> 内 <h2><a href="URL">标题</a></h2> + 摘要段。
    解析失败返回空列表（调用方降级 llm 档）。
    """
    results = []
    for block in re.split(r'<li class="b_algo"', html)[1:]:
        m = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>([\s\S]*?)</a>', block)
        if not m:
            continue
        url = _decode_bing_url(unescape(m.group(1)))
        if not url.startswith(("http://", "https://")):
            continue
        title = _strip_tags(m.group(2))
        if not title:
            continue
        sm = re.search(r'<p[^>]*>([\s\S]*?)</p>', block) or \
             re.search(r'<div class="b_caption"[^>]*>([\s\S]*?)(?:</div>|<ul)', block)
        snippet = _strip_tags(sm.group(1)) if sm else ""
        results.append({"title": title, "url": url, "snippet": snippet[:500]})
        if len(results) >= limit:
            break
    return results


class SearchSkill(BaseSkill):
    """信息搜索 Skill（web 真搜索 + llm 兜底）"""

    DEFAULT_PARAMETERS = [
        {"name": "query", "type": "string", "required": True, "description": "搜索关键词"},
        {"name": "engine", "type": "string", "required": False, "description": "搜索引擎", "default": "default"},
        {"name": "limit", "type": "number", "required": False, "description": "返回结果数量", "default": 5},
    ]

    def __init__(self):
        super().__init__()
        self.name = "search"
        self.description = "信息搜索与检索"
        self.parameters = self.DEFAULT_PARAMETERS

    async def execute(self, **kwargs) -> SkillResult:
        query = kwargs.get("query", "")
        engine = kwargs.get("engine", "default")
        limit = int(kwargs.get("limit", 5) or 5)

        if not query:
            return SkillResult(success=False, error="缺少 query 参数")

        # --- web 档：真联网搜索（默认；只有显式 engine=llm 才走兜底，
        #     避免模型自造 engine 别名时静默落兜底） ---
        if engine != "llm":
            # 原 query 路不依赖热榜/改写，先发起（与热榜+改写并行跑），
            # gather 时它往往已完成——省掉改写 LLM 阻塞首路的 2~3s
            base_fetch = asyncio.ensure_future(
                self._search_staggered(0, query, limit))
            # 热榜先行（免费无 key）：新闻/热点类问题常能直接命中热榜词条；
            # 2s 超时保护——热榜慢时不能拖住整条检索流水线
            try:
                hot_topics = await asyncio.wait_for(
                    self._fetch_hot_topics(), timeout=2.0)
            except Exception:
                hot_topics = []
            # 多路召回：简单/模糊问题先由 LLM 推理出补充查询
            # （时间锚点、主题拆解、维度补充），多路并发抓取后合并去重
            queries = [query]
            try:
                extra, hot_match, is_news = await self._rewrite_queries(
                    query, hot_topics)
                if hot_match:
                    # 热榜命中词条插到原问题之后：它是事件原词，召回率最高
                    queries.insert(1, hot_match)
                if extra:
                    queries.extend(extra)
                    logger.info(
                        f"[Search] 多路改写: {extra} hot={hot_match} news={is_news}")
            except Exception as e:
                logger.warning(f"[Search] 查询改写失败，单路搜索: {e}")
                is_news = False
            try:
                # 新闻事件类额外加今日头条信息流一路（事件报道的对口源：
                # 全网搜常混进百科/政府网——2026-12-12 用户反馈）。
                # 各路错峰 0.25s 发起：并发连打同一搜索引擎易触发降质
                # （任务141 持仓分析生产实测逐轮 16→2→2→1 条递减）
                # 原 query 路（base_fetch）已在跑，收编进 gather；
                # 热榜命中词条路 + 其余改写路错峰序号从 1 起，与首路错开瞬间
                _mid = ([hot_match] if hot_match else []) + list(extra)
                _tasks = [base_fetch] + [
                    self._search_staggered(i + 1, q, limit)
                    for i, q in enumerate(_mid)]
                if is_news:
                    _tasks.insert(1, self._search_staggered(
                        1, query, limit, toutiao=True))
                fetched = await asyncio.gather(
                    *_tasks,
                    return_exceptions=True,
                )
                # 按路轮询交织合并 + URL 精确去重（确定性操作）：
                # 单路（尤其原 query）结果烂时不会霸占前排，各路都有机会在前
                batches = []
                for res in fetched:
                    if isinstance(res, BaseException):
                        logger.warning(f"[Search] 单路抓取失败: {res}")
                        continue
                    batches.append(res)
                results, seen = [], set()
                for i in range(max((len(b) for b in batches), default=0)):
                    for b in batches:
                        if i < len(b):
                            u = b[i].get("url") or ""
                            if u and u not in seen:
                                seen.add(u)
                                results.append(b[i])
                if results:
                    # 质量筛选（判断型 → LLM，第一轮就做）：搜索引擎对部分
                    # query 会返回字典/词条页等明显不相关结果，先筛再交付。
                    # 4s 超时保护：筛选是判断型辅助，慢时原样交付不拖死检索
                    try:
                        results = await asyncio.wait_for(
                            self._filter_results(query, results), timeout=4.0)
                    except asyncio.TimeoutError:
                        logger.warning("[Search] 结果筛选超时(4s)，原样交付")
                    except Exception as e:
                        logger.warning(f"[Search] 结果筛选失败，原样交付: {e}")
                    results = results[:max(limit * 3, 15)]
                    return SkillResult(
                        success=True,
                        data={
                            "query": query,
                            "results": results,
                            "engine": "bing",
                            "source": "web",
                            "count": len(results),
                            "queries": queries,
                        },
                        metadata={"result_count": len(results), "source": "web"},
                    )
            except Exception as e:
                logger.warning(f"[Search] 必应搜索失败，降级 LLM: {e}")

        # --- llm 档：联网不可用时的兜底（URL 可能不准确） ---
        try:
            results = await self._search_llm(query, limit)
            return SkillResult(
                success=True,
                data={
                    "query": query,
                    "results": results,
                    "engine": "llm",
                    "source": "llm",
                    "count": len(results),
                },
                metadata={"result_count": len(results), "source": "llm"},
            )
        except Exception as e:
            logger.error(f"[Search] 搜索失败: {e}")
            return SkillResult(success=False, error=str(e))

    async def _fetch_hot_topics(self, limit: int = 50) -> list:
        """拉取今日头条热榜（公开 JSON、免 key、无反爬）。失败返回 []。"""
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(8.0), follow_redirects=True, trust_env=False,
                headers={"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9"},
            ) as client:
                resp = await client.get(
                    "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc")
                data = resp.json().get("data") or []
                return [
                    str(it.get("Title") or "").strip()
                    for it in data[:limit] if it.get("Title")
                ]
        except Exception as e:
            logger.warning(f"[Search] 热榜拉取失败（降级无热榜）: {e}")
            return []

    async def _rewrite_queries(self, query: str, hot_topics: list) -> tuple:
        """简单/模糊问题 → (多路补充查询, 热榜命中词条, 是否新闻事件类)。

        给原则不给例子：时间锚点推理、主题拆解、维度补充、关键词化；
        首词规则按"词典是否会单独收录"判断，不穷举具体词。
        热榜命中由 LLM 判断（判断型 → LLM），没命中返回 ""。
        """
        now = datetime.now()
        weekday = "一二三四五六日"[now.weekday()]
        hot_block = "\n".join(f"- {t}" for t in hot_topics[:50]) or "（热榜获取失败）"
        prompt = f"""你是检索查询规划器。用户想了解的信息是：{query}
当前时间：{now.strftime('%Y-%m-%d')} 星期{weekday}

当前热榜（今日头条，50 条）：
{hot_block}

任务一：判断热榜中是否有与用户问题直接相关的词条（同一事件/同一主体）。有则把该词条原样写入 hot_match（只写最相关的 1 条，没有则留空字符串 ""）——热榜词条是该事件的全网热词，作为检索词召回率最高。

任务二：生成最多 6 个补充检索查询（主体较多时每个主体一路，不要漏），原则：
1. 时间锚点：根据当前时间推理用户关心的真实时间范围（如最近的交易日、工作日、本周），把问题里隐含的时间具体化成检索词
2. 主题拆解：把模糊主题拆成它涉及的具体专有名词（指标、机构、标的、事件主体等），**每个具体实体各自成为一个独立查询，一个查询只聚焦一个实体或一个方面**——不要把多个实体堆进同一个查询
3. 维度补充：补充用户没明说、但这类问题的答案通常涵盖的相关方面
4. 检索词要短、关键词化，适合搜索引擎输入；**每个补充查询的第一个词必须是一个词典不会单独收录的具体复合词（如完整机构名、人名、事件短语）**——会被词典单独收录的通用常见词（国家名、通用物品名等）不能做首词，搜索引擎对这类开头常返回词条解释页
5. **最小词集**：每个查询只保留必需的核心词（一个主体+一个意图词，最多两三个词组）。删除冗余：股票代码、年份堆砌、"最新/行情/业绩/评级/目标价"这类罗列式长尾堆砌——长尾大杂烩查询会严重降低召回（实测单实体短查询召回远好于多维度堆砌）；一次只问一个点
6. **只针对当前问题**：查询只能用当前问题自身的关键词，**删除与当前问题无关的其他话题词**（如对话历史中出现过的其他事件、人物、故事）——把历史话题掺进检索词会稀释相关性，检索结果会被带偏
7. **证券主体防拆分（两段式）**：当查询主体是股票/上市公司/基金等证券标的时，该路查询写成两段式：**完整主体词 + 一个空格 + `site:quote.eastmoney.com`**，中间不插任何其他词——通用搜索会把主体名拆成单字或地名（实测"东材科技"变"东"字字典页、"宁德时代"变"宁德市"政府网），两段式站点限定 5/5 稳定命中主体行情页；**实测在中间插"股价/行情"等意图词会让查询整体崩掉返回空或单字页**。需要价格、财报、异动等维度时，另发一路不带 site 的"主体+维度词"短查询（新闻维度由新闻源兜底）。事件类、人物类查询不加此限定

任务三：判断用户问题是否在问**近期发生的事件/新闻/热点**（发生了什么事、某事件的进展、某人怎么了），**以及上市公司财报发布、股价异动、个股行情点评等时效性证券信息**——是则 is_news=true（会额外去新闻资讯源检索），知识性/概念性/资料性问题为 false。

若用户问题本身已经足够具体（明确的对象 + 明确的时间或范围限定），任务二可返回 []。
只输出 JSON 对象，格式：{{"hot_match": "词条或空", "queries": ["q1","q2"], "is_news": false}}，不要任何其他文字。"""
        llm_factory = LLMFactory.get_instance()
        response = await llm_factory.chat(
            messages=[{"role": "user", "content": prompt}],
            strategy="cost",
            temperature=0.3,
            max_tokens=600,
        )
        m = re.search(r"\{[\s\S]*\}", response.content or "")
        if not m:
            return [], "", False
        try:
            obj = json.loads(m.group())
        except Exception:
            return [], "", False
        hot_match = str(obj.get("hot_match") or "").strip()
        raw = obj.get("queries")
        if not isinstance(raw, list):
            raw = []
        out = [str(q).strip() for q in raw if isinstance(q, str) and q.strip()]
        out = [q for q in out if q != query][:6]
        if hot_match == query:
            hot_match = ""
        is_news = bool(obj.get("is_news") is True)
        return out, hot_match, is_news

    async def _filter_results(self, query: str, results: list) -> list:
        """LLM 筛掉明显不相关的搜索结果（判断型任务用 LLM，不用规则穷举）。

        搜索引擎对部分 query 会返回词典/单字词条、无关百科等噪音页。
        筛选失败原样返回；筛空说明都不相关，也原样返回（宁滥勿缺，
        由上层观察/总结再判断）。
        """
        lines = [
            f"{i}. {(r.get('title') or '')[:80]} | {(r.get('snippet') or '')[:120]}"
            for i, r in enumerate(results)
        ]
        prompt = f"""以下是搜索引擎针对查询「{query}」返回的结果列表：
{chr(10).join(lines)}

筛掉与该查询明显不相关的条目，保留相关的，按相关度从高到低。这些情况一律筛掉：
- 标题是词典/百科词条解释的页面（讲字词、概念、国家、机构的通用介绍，不是事件报道）
- 与查询事件无关的通用导航页、首页、招聘/营销页
只输出保留条目的序号组成的 JSON 数组，如 [3,1,5]；若全部不相关输出 []。不要输出任何其他文字。"""
        llm_factory = LLMFactory.get_instance()
        response = await llm_factory.chat(
            messages=[{"role": "user", "content": prompt}],
            strategy="cost",
            temperature=0.0,
            max_tokens=300,
        )
        m = re.search(r"\[[\s\S]*\]", response.content or "")
        if not m:
            return results
        idx = json.loads(m.group())
        kept = [
            results[i] for i in idx
            if isinstance(i, int) and 0 <= i < len(results)
        ]
        return kept if kept else results

    async def _search_bing(self, query: str, limit: int) -> list:
        """抓取必应结果页并解析。返回 [] 表示解析失败（调用方降级）。"""
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(15.0),
            follow_redirects=True,
            trust_env=False,
            headers={"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9"},
        ) as client:
            resp = await client.get(
                _BING_URL, params={"q": query, "count": max(limit * 2, 10)},
            )
            resp.raise_for_status()
            results = parse_bing_results(resp.text, limit)
            # 确定性噪音剔除：百度百科词条页（baike.baidu.com/item/ 是稳定
            # 结构，词条解释对事件类查询是纯噪音）——域名路径特征过滤属
            # 确定性操作；语义相关性判断仍交给 LLM 筛选
            return [r for r in results if "baike.baidu.com/item/" not in r.get("url", "")]

    async def _search_staggered(
        self, idx: int, query: str, limit: int, toutiao: bool = False
    ) -> list:
        """错峰发起的搜索（idx*0.12s 延迟），防并发连打触发引擎降质。

        0.12s 仍是错峰（不同瞬间发起），但总启动偏移从 0.25*N 降到
        0.12*N，6 路省约 0.8s（2026-12-12 用户反馈检索慢）。"""
        if idx:
            await asyncio.sleep(0.12 * idx)
        if toutiao:
            return await self._search_toutiao(query, limit)
        return await self._search_bing(query, limit)

    async def _search_toutiao(self, query: str, limit: int = 10) -> list:
        """今日头条信息流搜索（新闻/事件类查询的对口源，公开页无反爬）。

        新闻类 query 在全网搜常混进百科/政府网，事件报道在头条站内命中率高。
        解析：article_url 为锚，同对象窗口取 title+abstract。
        """
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(12.0),
                follow_redirects=True,
                trust_env=False,
                headers={"User-Agent": _UA},
            ) as client:
                resp = await client.get(
                    "https://so.toutiao.com/search",
                    params={"keyword": query, "pd": "information", "dvpf": "pc"},
                )
                if resp.status_code != 200:
                    return []
                results, seen = [], set()
                for m in re.finditer(
                    r'"article_url":"(https?://(?:www\.)?toutiao\.com/group/\d+/)"', resp.text
                ):
                    url = m.group(1)
                    if url in seen:
                        continue
                    seen.add(url)
                    window = resp.text[max(0, m.start() - 2000): m.end() + 2000]
                    tm = re.search(r'"title":"((?:[^"\\]|\\.)+)"', window)
                    if not tm:
                        continue
                    try:
                        title = json.loads(f'"{tm.group(1)}"')
                    except Exception:
                        title = tm.group(1)
                    title = re.sub(r"</?em>", "", title).strip()
                    am = re.search(r'"abstract":"((?:[^"\\]|\\.)+)"', window)
                    snippet = ""
                    if am:
                        try:
                            snippet = json.loads(f'"{am.group(1)}"').strip()
                        except Exception:
                            snippet = ""
                    results.append({
                        "title": title, "url": url,
                        "snippet": snippet or title,
                        "source": "bing" if "bing" in url else "",
                    })
                    if len(results) >= limit:
                        break
                return results
        except Exception as e:
            # 失败必须返回 list：调用方按"路"合并，返回三元组会让
            # b[i].get("url") 抛 AttributeError，拖垮整条 web 检索降级 LLM
            logger.warning(f"[Search] 头条信息流抓取失败（本路跳过）: {str(e)[:80]}")
            return []

    async def _search_llm(self, query: str, limit: int) -> list:
        """LLM 凭知识给参考结果（兜底）。"""
        llm_factory = LLMFactory.get_instance()
        prompt = f"""请根据你的知识库，搜索/提供关于"{query}"的相关信息。
请返回 {limit} 条相关信息，每条包含：
1. 标题
2. 简要描述
3. 相关度评分(0-1)

格式要求：返回 JSON 数组"""
        response = await llm_factory.chat(
            messages=[{"role": "user", "content": prompt}],
            strategy="cost",
            temperature=0.3,
            max_tokens=1000,
        )

        content = response.content.strip()
        json_match = re.search(r"\[[\s\S]*\]", content)
        if json_match:
            results = json.loads(json_match.group())
            return results[:limit]

        return [{"title": query, "description": content[:500], "score": 0.8}]


# 导出执行入口
skill = SearchSkill()


async def execute(**kwargs) -> SkillResult:
    """Skill 执行入口"""
    return await skill.execute(**kwargs)
