---
name: heritage-knowledge
description: 回答陕西非物质文化遗产的知识问题——项目介绍、类别与级别、传承人、历史脉络、地域分布与相互关系，并标注来源。当用户问“这是什么非遗”“有哪些类别”“传承人是谁”“有什么历史”“还有哪些类似的”时使用。先查知识库与图谱再作答。不用于行程规划（用 travel-planning），不用于修改行程（用 plan-revision）。
allowed-tools:
  - search_heritage_knowledge
  - query_heritage
  - query_nearby
  - query_heritage_graph
  - internet_search
  - fetch_webpage
metadata:
  version: 2.0.0
---

# 非遗知识回答

## 何时使用

用户问非遗本身：项目、类别、级别、传承人、历史、地域关系。问行程安排时不要用本技能。

## 流程

1. **先检索再作答**。不要凭印象回答。
   - `search_heritage_knowledge`：取已发布知识库证据（语料原文）。
   - `query_heritage`：取项目结构化事实。
   - `query_heritage_graph`：查关系（同类别、同地域、朝代脉络）。
   - `query_nearby`：查附近项目。
2. **区分图谱关系与语料原文**，各自保留来源；不要把知识库检索说成实时联网核验。
3. **资料不足再联网**。用 `internet_search` 找线索、`fetch_webpage` 读原始页面；
   优先官方或一手来源，给出可辨认的来源链接。
4. **仍不确定就明说不知道**，不要补细节。

## 三种"没有"必须分清

| 情况 | 表现 | 该怎么说 |
|---|---|---|
| 能力未装配 | 结构化错误（`KNOWLEDGE_DEGRADED`） | 说明该能力当前不可用 |
| 确实没有匹配 | 成功的空结果（`count=0`） | 说没有查到，不推断"陕西没有这个地方" |
| 有结果但不完整 | 部分结果 + 缺失标注 | 给出结果并说明缺什么 |

把第一种说成第二种，会让用户以为"查不到就是不存在"。

## 边界

- 结论与来源一并给出；知识库来源与网络来源分别标注。
- 不把推测写成事实；不因"未核实"标签就编造具体店名、价格、电话或营业时间。
