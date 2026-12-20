---
name: search
description: 信息搜索与联网检索。涉及最新信息、实时数据、网页资料时必须先调本技能（真联网，返回真实标题/URL/摘要），不要凭记忆编造。简单或模糊的问题会自动做多路推理改写（时间锚点、主题拆解、维度补充）+ 热榜词条匹配（今日头条热榜）后并发检索合并，再用 LLM 筛掉词条/百科噪音页。返回 data.source=web 表示真实网页结果，source=llm 表示联网失败的知识库兜底（source 是返回字段，不是入参）。
version: 1.0.0
author: system
tags:
  - search
  - information
  - knowledge
risk: network
timeout: 30
retry: 1
stage: both
operation_targets:
  "*": [query]
usage: "必填 query（关键词/问题）即可，engine/limit 不用传（默认真联网搜索，简单模糊问题自动多路改写并发检索，联网失败自动降级）。query 只写当前问题自己的关键词：不带对话历史里其他话题的词、不堆股票代码和多维度罗列（长尾堆砌降召回）；股票/行情主体查询末尾加 site:quote.eastmoney.com（防主体被搜索引擎拆成单字/地名）。结果含 title/url/snippet 与 data.source（web=真实网页）、data.queries（实际用过的多路查询）。缺 query 被拦时补关键词重发。"
parameters:
  type: object
  properties:
    query:
      type: string
      description: "搜索关键词或问题"
      required: true
    engine:
      type: string
      description: "一般不用传。default=真联网搜索（默认）；llm=离线知识兜底"
      default: default
      enum: [default, llm]
      required: false
    limit:
      type: number
      description: "返回结果数量"
      default: 5
      required: false
---

# Search Skill

## 功能描述

搜索信息或回答问题。

### 适用场景

- 搜索技术文档
- 查找解决方案
- 获取背景知识
- 回答开放性问题

## 调用示例

```json
{
  "query": "Python 异步编程教程",
  "engine": "default",
  "limit": 3
}
```

## 返回格式

```json
{
  "success": true,
  "data": {
    "query": "Python 异步编程教程",
    "results": [
      {"title": "...", "url": "https://...", "snippet": "..."}
    ],
    "engine": "bing",
    "source": "web",
    "count": 3
  }
}
```
