# Agent 架构总览

[Agent 说明](../../README.md) · [执行与恢复](runtime.md) · [上下文与模型](context-and-models.md) · [持久化与状态](persistence.md) · [智能规划](../features/planning.md) · [知识能力](../features/knowledge.md)

Agent 是平台的智能问答与旅行规划服务。它以单个 FastAPI 进程提供两类接口：匿名知识问答在[一次请求](http://127.0.0.1:8010/api/v1/docs)内完成检索与作答；智能规划通过对话会话（Thread）和执行（Run）驱动多步工具调用，支持追问、中断恢复与攻略交付。

本文记录当前源码的分层、装配和依赖边界。具体机制分别见执行、上下文、持久化、规划与知识文档。

## 分层与目录

| 层 | 目录 | 职责 | 关键入口 |
| --- | --- | --- | --- |
| 接入层 | [`api_v1/`](../../api_v1/) | FastAPI 路由、请求模型、SSE 编码、会话身份与资源归属、错误映射 | [routes.py](../../api_v1/routes.py)、[planning_routes.py](../../api_v1/planning_routes.py)、[auth.py](../../api_v1/auth.py)、[sse.py](../../api_v1/sse.py) |
| 装配层 | [`bootstrap/`](../../bootstrap/) | 读取配置、装配模型与存储、接入可选能力、启动扫描与生命周期 | [dev_server.py](../../bootstrap/dev_server.py)、[composition.py](../../bootstrap/composition.py) |
| 应用编排 | [`orchestration/`](../../orchestration/) | 站点问答、Ask 答案校验与草稿同步、需求核对、报告交付 | [knowledge_answer.py](../../orchestration/knowledge_answer.py)、[planning_interaction.py](../../orchestration/planning_interaction.py)、[report/](../../orchestration/report/) |
| 运行时 | [`runtime/`](../../runtime/) | Run 生命周期、执行循环、中间件、上下文绑定、模型适配、工具目录与检查点 | [persistent_harness.py](../../runtime/execution/persistent_harness.py)、[loop.py](../../runtime/loop/loop.py)、[agent_kernel/](../../runtime/loop/agent_kernel/)、[checkpointing/](../../runtime/checkpointing/)、[model_provider/](../../runtime/model_provider/)、[tooling/](../../runtime/tooling/) |
| 上下文与提示词 | [`context/`](../../context/)、[`prompts/`](../../prompts/)、[`skills/`](../../skills/) | 上下文装配、转录解析、技能加载与系统提示 | [v1_context.py](../../context/v1_context.py)、[step_context.py](../../context/step_context.py)、[skill_loader.py](../../prompts/skill_loader.py) |
| 工具 | [`tools/`](../../tools/) | 模型可调用的交互、规划、报告、研究、知识与读取工具 | [agent_tools.py](../../tools/agent_tools.py)、[working_draft.py](../../tools/working_draft.py)、[report_preparation.py](../../tools/report_preparation.py)、[research_records.py](../../tools/research_records.py)、[knowledge_tools.py](../../tools/knowledge_tools.py) |
| 领域 | [`domain/`](../../domain/) | 规划需求、行程与路线校验、计划产物、研究报告的确定性规则 | [planning_draft/](../../domain/planning_draft/)、[itinerary/](../../domain/itinerary/)、[plan_artifacts/](../../domain/plan_artifacts/)、[research/](../../domain/research/) |
| 知识 | [`knowledge/`](../../knowledge/) | 语料切块与发布、Chroma 索引、本地嵌入、词面与向量检索、评测 | [retrieval/](../../knowledge/retrieval/)、[indexes/](../../knowledge/indexes/)、[ingestion/](../../knowledge/ingestion/)、[evaluation/](../../knowledge/evaluation/) |
| 基础设施 | [`infrastructure/`](../../infrastructure/) | MySQL 状态存储、对象存储、Neo4j 图谱、高德行程适配、网页读取、报告渲染模板 | [persistence/](../../infrastructure/persistence/)、[knowledge_graph/](../../infrastructure/knowledge_graph/)、[travel/](../../infrastructure/travel/)、[object_store.py](../../infrastructure/object_store.py)、[rendering/](../../infrastructure/rendering/) |
| 契约与支持 | [`core/contracts/`](../../core/contracts/)、[`threads/`](../../threads/)、[`personalization/`](../../personalization/)、[`observability/`](../../observability/) | 事件、错误、限制与协议定义；会话仓储协议与测试替身；长期记忆；运行留痕 | [limits.py](../../core/contracts/limits.py)、[errors.py](../../core/contracts/errors.py)、[ops_log.py](../../observability/ops_log.py) |

## 装配与依赖方向

进程入口是 `python -m Agent.bootstrap.dev_server`（[dev_server.py](../../bootstrap/dev_server.py)）。启动过程读取环境变量与 `Agent/.env`，校验模型、身份验证地址、检查点路径和 MySQL 连接，按配置装配技能目录、工具目录、旅行与图谱能力，然后交给 [composition.py](../../bootstrap/composition.py) 构造持久化运行时（`PersistentHeritageHarness`）与 FastAPI 依赖。

```mermaid
flowchart TB
    accTitle: Agent 服务分层与主要依赖方向
    accDescr: 接入层把请求交给站点问答编排、规划编排或执行管理。执行管理驱动执行循环，循环使用上下文、模型与工具调用领域规则与知识能力。数据落在 Agent MySQL、SQLite、Chroma、Neo4j 与 MinIO，身份验证经由 Django HTTP 接口完成。
    routes["接入层 · api_v1<br/>路由与请求模型 · 身份与资源归属 · SSE 编码"]
    qa["站点问答编排<br/>KnowledgeAnswerService<br/>限流 · 时限 · 证据筛选"]
    planning["规划与报告编排<br/>Ask 校验与草稿同步 · 需求核对 · 报告交付"]
    harness["运行时 · 执行管理<br/>PersistentHeritageHarness<br/>Run 生命周期 · 并发与租约 · 事件与转录"]
    engine["执行循环与内核<br/>ControlledLoop · agent_kernel<br/>上下文装配 · 模型适配 · 工具批规划 · 检查点与回执"]
    capability["领域、工具与外部能力<br/>规划/行程/报告规则 · 工作稿与研究记录<br/>语料检索 · 图谱查询 · 地图/路线/网页"]
    stores["持久化与外部服务<br/>MySQL heritage_agent_v1 · SQLite · Chroma · Neo4j · MinIO"]
    django["Django 业务服务<br/>会话验证与收藏桥"]
    llm["模型接口"]
    routes --> qa
    routes --> planning
    routes --> harness
    routes -->|身份校验| django
    qa --> capability
    qa --> llm
    planning --> capability
    planning --> stores
    planning --> harness
    harness --> engine
    harness --> stores
    engine --> capability
    engine --> llm
    capability --> stores
```

图中的实现模块与协议边界一一对应：`api_v1` 只依赖编排与运行时对外接口；工具通过组合根注入的依赖访问知识、外部服务与存储；领域规则不依赖 HTTP 或框架；`infrastructure` 承担具体数据库、对象存储和外部协议。框架能力方面，`create_agent` 只负责构造 LangGraph 执行图（[agent_kernel/\_\_init\_\_.py](../../runtime/loop/agent_kernel/__init__.py)），循环控制、工具调度、预算和中断语义由本项目代码维护。

### 请求入口分组

完整路由以 [routes.py](../../api_v1/routes.py)、[planning_routes.py](../../api_v1/planning_routes.py) 和 FastAPI 的 `/api/v1/docs` 为准。主要入口分组如下：

| 能力 | 入口 | 说明 |
| --- | --- | --- |
| 站点知识问答 | `POST /api/v1/knowledge/answer` | 匿名；支持 JSON 与 SSE，不创建规划会话 |
| 规划会话与执行 | `/api/v1/threads`、`/api/v1/threads/{thread_id}/runs` | 需要 Django 会话；同一 Thread 同时只允许一个活动 Run |
| 交互与运行控制 | `/runs/{run_id}/interactions/{interaction_id}/resume`、`/runs/{run_id}/cancel`、`/runs/{run_id}/recover` | 恢复挂起、取消执行、按状态约束接管持久工具边界 |
| 事件流 | `GET /api/v1/runs/{run_id}/events` | SSE，支持 `Last-Event-ID` 或 `after_event_id` 续传 |
| 计划与报告 | `/api/v1/plans`、`/plans/{plan_id}/reports`、`/revisions/{revision_id}/artifacts`、`/artifacts/{artifact_id}/content` | 读取保存的攻略版本与 HTML 正文 |
| 健康检查 | `GET /api/v1/health/live`、`/api/v1/health/ready`、`/api/v1/health/diagnostics` | 前两项匿名；诊断需登录 |

### 必填与可选能力

| 配置/能力 | 缺失或异常时的实际行为 |
| --- | --- |
| 模型（`LLM_PROVIDER`、`LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY` 或测试工厂） | 装配失败，服务不启动 |
| 身份验证地址（`AGENT_DEV_IDENTITY_VERIFY_URL`） | 装配失败；请求阶段上游不可用返回 503 |
| 检查点数据库（`AGENT_CHECKPOINT_DB`） | 持久化组合拒绝启动，不回退进程内存储 |
| Agent MySQL（固定库名 `heritage_agent_v1`） | 启动失败；不连接 Django 业务库 |
| 知识检索（`AGENT_DEV_PUBLISHED_CORPUS_ID`、`AGENT_DEV_KNOWLEDGE_PERSIST_DIR`、`AGENT_DEV_KNOWLEDGE_MODEL_PATH`） | 三项全缺则不注册 RAG 工具；只填部分键视为配置错误；三项已配置但指定语料未发布则拒绝启动；工具已注册但运行期能力不可用返回 `KNOWLEDGE_DEGRADED` |
| 图谱只读（`NEO4J_URI`、`NEO4J_USER`、`NEO4J_PASSWORD`） | 三项全缺则不注册图谱工具；仅配置部分键视为配置错误并拒绝启动；运行期连接失败触发熔断并返回知识不可用错误 |
| 旅行地图能力（`AGENT_DEV_TRAVEL_PROVIDER_FACTORY`） | 未配置时不注册地图/路线/天气工具；配置后若 geocoding/poi/mcp_client 三项全缺则启动失败，部分缺项允许由消费方按能力缺席处理 |
| 高德 MCP 薄工具 | 发现失败时降级为工具缺席并在后台退避重发现 |
| MinIO（`MINIO_ENDPOINT`、`MINIO_ACCESS_KEY`、`MINIO_SECRET_KEY`） | 三项全缺时不装配对象存储，发布新报告与读取正文返回不可用；仅配置部分键时拒绝启动；不静默写入数据库 |
| 技能目录（`Agent/skills/*/SKILL.md`） | 启动时全量校验，格式非法即启动失败 |

## 关键边界

- **数据库归属**。会话、Run、事件、转录、计划与报告元数据存于 Agent 专用 MySQL `heritage_agent_v1`；业务数据与用户身份归 Django 的 MySQL 业务库，Agent 在线服务不读取业务 MySQL（语料与图谱维护命令另以只读账号从业务库同步）。
- **跨服务身份**。Agent 通过 HTTP 调用 Django 的 `/api/agent-auth/verify/` 与收藏接口（[auth.py](../../api_v1/auth.py)），不信任客户端自报的用户标识头；同一 Thread、Run、计划、报告均按 `user_id` 校验归属。
- **执行现场与持久状态分离**。LangGraph 检查点、工具回执与阶段回执落在 `AGENT_CHECKPOINT_DB` 指向的 SQLite；进程重启不会自动续跑执行中的 Run，由 Startup Reconcile 按配置报告或收敛为终态。
- **报告正文唯一来源**。报告 HTML 保存在 MinIO，MySQL `artifacts` 只保存版本、请求参数、内容哈希与对象位置；未配置 MinIO 时不能发布新报告。
- **知识与图谱的只读边界**。图谱查询只读 Neo4j，排除 `delisted` 节点；语料查询只使用已发布 revision 且 `scope=public` 的片段。语料与图谱的同步由独立维护命令执行，服务运行与对话不触发导入。

## 阅读路径

1. 理解执行与恢复：[runtime.md](runtime.md)
2. 理解上下文的组装与模型调用：[context-and-models.md](context-and-models.md)
3. 理解数据落在哪里、如何恢复：[persistence.md](persistence.md)
4. 理解规划与报告交付：[planning.md](../features/planning.md)
5. 理解问答与知识维护：[knowledge.md](../features/knowledge.md)
6. 本地启动与配置：[Agent/README.md](../../README.md)
