# 陕西非遗 · 从一门手艺到一段行程

陕西非物质文化遗产展示与旅行规划平台。访客可以在地图上发现非遗项目，了解它的来历与传承，也可以把一次兴趣探索带进对话，和旅行 Agent 一起安排去哪里、何时出发、现场能体验什么。

[非遗地图](frontend/pages/heritage-map.html) · [旅行工作台](frontend/pages/agent-workbench.html) · [执行内核](Agent/runtime/loop/agent_kernel/) · [测试与验证](.github/workflows/ci.yml) · [作品声明](LICENSE)

## 一场皮影戏，能不能排进周六下午？

> 我想带父母看看华县皮影，最好能看一场演出。下午从西安出发，晚上还要坐高铁，别让老人走太远。

这个问题里，最容易查到的是皮影戏的介绍。最影响出行决定的却是三个细节。

| 旅行者关心什么 | 规划时怎样判断 |
| --- | --- |
| 到了能看到演出吗？ | 分开核对场馆开放、当日场次和预约条件。只有开放信息时，把演出列为待确认，并给出不依赖演出的备选。 |
| 带父母走得动吗？ | 区分场馆、入口和附近同名地点。核对交通方案时，把下车后的步行也考虑进去。 |
| 会不会误车？ | 从高铁出发时间倒推，给进站留出时间，再检查散场后能否赶到正确的车站。时间冲突时，优先保住返程。 |

如果旅行者接着说“演出不看了，换成近一点的展馆”，工作台可以在原行程上修改这一段，重新检查前后的交通衔接。同行人、返程和其他已确认安排仍是这次修改的依据。

*以上是规划场景示例。演出、预约和交通信息需要按实际出行日期查询。*

## 从项目详情到随身攻略

**出发前了解非遗。** [项目详情](frontend/pages/heritage-detail.html)承载历史渊源、技艺特色与保护传承。[地图](frontend/pages/heritage-map.html)把项目放回具体的地方，[社区](frontend/pages/forum.html)让访客分享自己的见闻和创作。

**在对话里制定计划。** Agent 根据问题选择查询工具。遇到影响方案的缺失信息，可以暂停提问，收到回答后继续。旅行者可以先看工作稿，再决定是否调整行程或生成攻略。

**路上快速查阅。** [HTML 攻略](Agent/orchestration/report_delivery.py)从已确认的行程版本生成，优先呈现出发时间、到达方式、现场看点、预约提醒和备选安排。想深入了解一门技艺时，可以回到项目详情继续阅读。

## 系统如何协作

```mermaid
flowchart TB
    Web["访客网站 · 旅行工作台"] --> Gateway["Nginx"]
    Admin["Vue 管理后台"] --> Gateway
    Gateway -->|业务 API| Django["Django · 项目、用户与社区"]
    Gateway -->|对话与进度流| Agent["FastAPI · LangGraph 执行内核"]
    Agent -->|会话身份校验| Django
    Agent --> Research["研究工具"]
    Research --> Local["本地语料与知识图谱"]
    Research --> Online["地图与在线检索"]
    Agent --> Draft["版本化行程工作稿"]
    Draft --> Guide["HTML 攻略"]
```

### 哪些信息可以写进行程？

项目资料可以说明一门技艺在哪里流传，却不能证明某个场馆周六有演出。系统把资料来源分开使用。

- **项目与传承资料**由 Django 和 MySQL 管理。[本地检索](Agent/knowledge/)通过 BGE 与 Chroma 查找相关语料，[知识图谱](Agent/infrastructure/knowledge_graph/)通过 Neo4j 查询项目关系和邻近线索。
- **当天的体验条件**由 Agent 按需查找。[研究记录](Agent/tools/research_records.py)保存工具实际返回的结果，供后续对话回查。没有查到场次时，攻略应保留不确定性。
- **路线与时间**以工具观测为依据。假设工作稿给转场留了 20 分钟，路线查询却需要 35 分钟，[时间校验](Agent/domain/itinerary/route_timing.py)会将差异和可能的后续冲突交给 Agent 处理。

### 为什么修改一站不必重写整份攻略？

[行程工作稿](Agent/tools/working_draft.py)按活动保存，编辑时携带需求版本和工作稿修订号。这样可以识别基于旧版本的修改，也能在替换活动后重新核对相邻路段。[攻略交付](Agent/orchestration/report_delivery.py)单独保存生成结果，便于区分正在讨论的方案与已经交付的版本。

### 长对话怎样接着做？

[执行状态](Agent/runtime/loop/agent_state.py)分别维护工具调用、恢复所需的消息和供模型使用的历史。[上下文构建](Agent/context/step_context.py)按当前步骤选取信息，工作台通过 SSE 显示执行进度。提问暂停后，[持久化执行层](Agent/runtime/persistent_harness.py)负责从已保存的状态继续。

## 工程导览

| 阅读入口 | 值得关注的实现 |
| --- | --- |
| [访客端](frontend/) · [管理端](admin-frontend/src/) | 原生 JavaScript 工作台、地图与社区，Vue 管理界面 |
| [Django 业务接口](backend/heritage_api/api/) | 用户身份、非遗项目、社区与内容管理 |
| [Agent 执行内核](Agent/runtime/loop/agent_kernel/) · [工具](Agent/tools/) | 模型调用、工具调度、交互暂停与恢复 |
| [行程领域模型](Agent/domain/itinerary/) · [事实核验规则](shared/fact_policy.py) | 地点识别、时间冲突、返程约束和资料来源 |
| [持续集成](.github/workflows/ci.yml) | Agent 契约与组件测试、Django 测试、访客端单测、管理端测试与构建 |

### 运行条件

[Docker Compose](compose.yaml) 描述各服务的连接方式。[根配置](.env.example)管理基础设施参数，[Django 配置](backend/.env.example)和 [Agent 配置](Agent/.env.example)分别管理业务服务与模型工具。管理端由 Vite 单独构建。

仓库提供数据库结构和迁移代码，不随附可还原线上内容的数据库备份。知识检索依赖另行准备的[模型与语料索引](Agent/data/README.md)，地图、在线检索和模型调用取决于相应的服务配置。仅启动服务无法复现完整的旅行规划体验。

## 作品展示与授权

**Elaine-one · 个人技术作品**

欢迎浏览源码、了解设计思路。除法律、平台条款及既有有效许可允许的情形外，部署、使用、修改或分发须事先取得权利人书面许可。第三方内容适用各自条款。详见 [LICENSE](LICENSE)。
