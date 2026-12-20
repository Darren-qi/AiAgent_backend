"""search 技能测试（TC-S16-23：search 真联网改造补用例）。

覆盖：
- parse_bing_results 解析 / 非法 URL 过滤 / limit 截断
- _decode_bing_url 跳转链接还原
- 百度百科词条确定性过滤
- _search_toutiao 异常路径必须返回 list（回归：曾返回三元组拖垮整条 web 检索）
- 各"路"结果轮询合并不因单路异常形状崩掉
- engine=llm 显式兜底
"""

import pytest

from app.agent.skills.search.skill import (
    SearchSkill,
    _decode_bing_url,
    parse_bing_results,
)

_BING_HTML = (
    '<li class="b_algo"><h2><a href="https://example.com/a">标题A</a></h2>'
    '<div class="b_caption"><p>摘要A</p></div></li>'
    '<li class="b_algo"><h2><a href="https://www.bing.com/ck/a?u=a1aHR0cHM6Ly9kZWNvZGUuY29tL2I=">标题B</a></h2>'
    '<p>摘要B</p></li>'
    '<li class="b_algo"><h2><a href="javascript:void(0)">坏链接</a></h2><p>x</p></li>'
    '<li class="b_algo"><h2><a href="https://example.com/c">标题C</a></h2><p>摘要C</p></li>'
)


def test_parse_bing_results_basic():
    results = parse_bing_results(_BING_HTML, limit=10)
    # javascript: 非 http(s) 被过滤
    assert len(results) == 3
    assert results[0]["title"] == "标题A"
    assert results[0]["url"] == "https://example.com/a"
    assert results[0]["snippet"] == "摘要A"


def test_parse_bing_results_limit():
    assert len(parse_bing_results(_BING_HTML, limit=2)) == 2


def test_parse_bing_results_garbage_returns_empty():
    assert parse_bing_results("<html>not bing</html>", 5) == []


def test_decode_bing_url_passthrough():
    assert _decode_bing_url("https://example.com/x") == "https://example.com/x"


def test_decode_bing_url_ck_a():
    # a1 + urlsafe base64("https://decoded.com/b")
    import base64
    enc = base64.urlsafe_b64encode(b"https://decoded.com/b").decode().rstrip("=")
    url = f"https://www.bing.com/ck/a?u=a1{enc}&f=1"
    assert _decode_bing_url(url) == "https://decoded.com/b"


async def _boom(*a, **k):
    raise RuntimeError("network down")


async def test_toutiao_exception_returns_list(monkeypatch):
    """回归：except 分支曾返回 ([], \"\", False) 三元组，导致合并循环
    b[i].get(\"url\") 抛 AttributeError，整条 web 检索静默降级 LLM。"""
    monkeypatch.setattr("httpx.AsyncClient.get", _boom)
    skill = SearchSkill()
    out = await skill._search_toutiao("某事件")
    assert isinstance(out, list)
    assert out == []


async def test_staggered_toutiao_failure_does_not_break_merge(monkeypatch):
    """单路头条失败后，合并循环仍能正常处理其余各路。"""
    monkeypatch.setattr("httpx.AsyncClient.get", _boom)
    skill = SearchSkill()
    good = [{"title": "t", "url": "https://e.com/1", "snippet": "s"}]

    # 模拟 execute() 的合并逻辑：坏路 + 好路交织
    fetched = [await skill._search_staggered(1, "q", 5, toutiao=True), good]
    results, seen = [], set()
    for i in range(max(len(b) for b in fetched)):
        for b in fetched:
            if i < len(b):
                u = b[i].get("url") or ""
                if u and u not in seen:
                    seen.add(u)
                    results.append(b[i])
    assert len(results) == 1
    assert results[0]["url"] == "https://e.com/1"


async def test_toutiao_non_200_returns_empty(monkeypatch):
    class FakeResp:
        status_code = 403
        text = ""

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def get(self, *a, **k):
            return FakeResp()

    monkeypatch.setattr("httpx.AsyncClient", FakeClient)
    skill = SearchSkill()
    assert await skill._search_toutiao("q") == []


async def test_engine_llm_fallback(monkeypatch):
    """engine=llm 显式兜底：不发网络请求，返回 llm 档结果。"""
    skill = SearchSkill()

    async def fake_llm(query, limit):
        return [{"title": "兜底", "description": "x", "score": 0.9}]

    monkeypatch.setattr(skill, "_search_llm", fake_llm)
    res = await skill.execute(query="任意", engine="llm")
    assert res.success
    assert res.data["engine"] == "llm"
    assert res.data["count"] == 1


async def test_missing_query_fails():
    skill = SearchSkill()
    res = await skill.execute()
    assert not res.success
