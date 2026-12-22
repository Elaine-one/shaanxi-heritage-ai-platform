# 非遗问答与旅行规划服务

[平台总览](../README.md) · [业务服务](../backend/README.md) · [运行数据](data/README.md) · [测试指南](tests/README.md)

服务提供两条请求路径。站点问答在一次 HTTP 请求内完成检索和作答。智能规划围绕用户会话运行，允许多步调用工具、暂停提问、恢复执行和交付攻略。

[服务架构](#服务架构) · [站点问答](#站点问答) · [智能规划](#智能规划) · [状态与恢复](#状态与恢复) · [本地开发](#本地开发) · [维护与发布](#知识查询与人工维护)

## 服务架构

[服务入口](bootstrap/dev_server.py)读取配置并准备模型、身份校验、存储和可选能力。[依赖装配](bootstrap/composition.py)把这些实现交给 FastAPI。下图按职责展开运行时，框内是同一进程中的模块。装配在启动时完成。

```mermaid
flowchart TB
    accTitle: Agent 的两个入口与规划运行时分层
    accDescr: 站点问答进入独立问答服务。规划通过会话和执行管理进入 LangGraph，按需使用上下文、模型、工具和领域规则。
    subgraph entry["接入层 · api_v1"]
        q["站点问答<br/>knowledge/answer"]
        p["智能规划<br/>threads · runs · plans"]
    end
    q --> qa["问答编排<br/>KnowledgeAnswerService"]
    p --> auth["会话身份与资源归属"]
    auth --> harness["执行管理 · PersistentHeritageHarness<br/>启动 · 恢复 · 取消 · 事件"]
    subgraph runtime["规划执行层 · runtime"]
        harness --> loop["ControlledLoop<br/>LangGraph 执行图"]
        loop --> ctx["上下文装配<br/>历史 · 工作稿 · 技能"]
        loop --> dispatch["工具调度<br/>发现 · 权限 · 回执"]
    end
    ctx --> model["模型适配<br/>协议 · 用量 · 流式输出"]
    qa --> model
    qa --> kb["公开语料检索<br/>词面与向量召回"]
    dispatch --> kb
    dispatch --> ext["外部查询<br/>图谱 · 搜索 · 地图 · 天气"]
    dispatch --> domain["领域规则与交付<br/>证据 · 行程 · 攻略版本"]
    harness --> storage["持久化<br/>会话 · 事件 · 检查点"]
    domain --> storage
```

| 职责 | 关键实现 | 维护边界 |
| --- | --- | --- |
| 接口与身份 | [路由](api_v1/routes.py)、[请求模型](api_v1/schemas.py)、[事件流](api_v1/sse.py) | 区分匿名请求与用户资源，返回可公开的结果和错误 |
| 应用编排 | [站点问答](orchestration/knowledge_answer.py)、[规划交互](orchestration/planning_interaction.py)、[报告交付](orchestration/report_delivery.py) | 组合一次业务操作所需的能力，处理结果与失败 |
| 运行时 | [执行管理](runtime/persistent_harness.py)、[循环](runtime/loop/loop.py)、[内核](runtime/loop/agent_kernel/) | 控制并发、预算、中断、恢复和事件顺序 |
| 上下文与模型 | [步骤上下文](context/step_context.py)、[提示词](prompts/)、[技能](skills/README.md)、[模型适配](runtime/model_provider.py) | 为当前步骤选取信息，隔离供应方协议 |
| 工具与领域 | [工具目录](runtime/tool_catalog.py)、[工具实现](tools/)、[领域模型](domain/) | 工具接收操作意图，领域规则约束证据、时间和版本 |
| 存储与外部服务 | [持久化](infrastructure/persistence/)、[图谱](infrastructure/knowledge_graph/)、[交通](infrastructure/travel/)、[网页读取](infrastructure/web/) | 处理具体数据库、外部协议和资源生命周期 |

[公共契约](core/contracts/)定义跨层使用的标识、事件、限制和错误类型。排查一项功能时，从实际路由找到注入的服务，再追踪具体实现，比按目录顺序阅读更直接。

## 站点问答

**入口**　访客页面右下角的[悬浮助手](../frontend/js/components/knowledge-assistant.js)。无需创建规划会话。接口支持普通 JSON 和 SSE，问题最长 500 字符，客户端可附带最近三轮问答。

```mermaid
sequenceDiagram
    accTitle: 站点问答的检索与流式响应
    participant UI as 悬浮助手
    participant API as FastAPI
    participant QA as 问答服务
    participant KB as 语料检索
    participant LLM as 模型
    UI->>API: POST /api/v1/knowledge/answer
    API->>QA: 问题与最近问答
    QA->>QA: 检查并发、频率和任务时限
    QA->>KB: 按当前主题构造检索词
    KB-->>QA: 候选证据、主体覆盖和歧义
    QA->>QA: 仅选择公开证据，最多三条
    QA->>LLM: 问题、上下文、证据和可用状态
    opt SSE 增量输出
        LLM-->>QA: 正文片段
        QA-->>API: 增量
        API-->>UI: content_delta
    end
    LLM-->>QA: 完整结果
    QA->>QA: 校验状态和正文
    alt 成功
        QA-->>API: 回答、状态与适用的来源
        API-->>UI: done 或 JSON
    else 已开始推流后发生服务错误
        API-->>UI: error
    end
```

### 追问如何使用上下文

第一轮问“安塞腰鼓有什么特点？”，第二轮问“它通常在什么场合表演？”。遇到指代或缺少主体的追问时，[检索词构造](orchestration/knowledge_answer.py)将最近一个问题补到当前问题之后。如果下一轮明确改问“华阴老腔”，检索改用新问题，减少旧主题干扰。发给模型的对话历史与用于检索的文字各有用途。

[语料检索器](knowledge/corpus_retrieval.py)结合词面与向量候选、实体匹配和相关性筛选。问答服务从中选择公开片段，并为来源编号。它没有调用规划工具循环，也不会把本次问答存成旅行计划。

| 结果 | 页面如何理解 |
| --- | --- |
| `answered` | 有公开证据支持的回答，随结果返回来源 |
| `not_found` | 资料不足。不能据此断言某个项目或活动不存在 |
| `conversation` | 一般对话，不附非遗资料来源 |
| 服务不可用、超时、限流 | 属于请求失败。检查检索配置和服务状态，不能按“没有资料”处理 |

没有公开证据时，服务只接受后两种正常状态。接入方应以最终结果为准，不能用部分文字推断回答已经完成。断开匿名问答的流会取消仍在进行的问答任务。

最小请求示例，适用于本地独立服务且已装配检索能力的环境。该请求可能产生模型费用。

```bash
curl -N http://127.0.0.1:8010/api/v1/knowledge/answer \
  -H 'Content-Type: application/json' -H 'Accept: text/event-stream' \
  -d '{"question":"安塞腰鼓有哪些表演特点？","previous_turns":[]}'
```

验证入口：[问答接口测试](tests/api/test_knowledge_api.py) · [时限控制](tests/contract/test_knowledge_deadline_chain.py) · [前端结果呈现](../frontend/tests/unit/knowledge-answer-copy.test.cjs)

## 智能规划

**入口**　登录后进入[个人中心](../frontend/pages/profile.html)的「智能规划」，可以直接对话，也可以点击 ↗ 进入[完整工作台](../frontend/pages/agent-workbench.html)编辑行程和查看攻略。两种界面复用同一套规划接口。

一个 Thread 表示一段会话。一次用户提交会启动一次 Run。模型在一次 Run 中可以多次查询，也可以发起交互并等待回答。先通过 `POST /threads` 创建会话，或选择已有会话，再向 `POST /threads/{thread_id}/runs` 提交需求。下面展示一种可能的执行过程，查询顺序由模型根据任务决定。

```mermaid
sequenceDiagram
    accTitle: 登录用户提交旅行需求、回答追问并取得规划结果
    participant UI as 规划界面
    participant API as 规划 API
    participant DJ as Django
    participant Run as 执行管理
    participant Core as 执行图
    UI->>API: 选择会话并提交需求
    API->>DJ: 验证会话与请求身份
    DJ-->>API: 用户标识
    API->>API: 检查 Thread 归属
    API->>Run: 启动 Run
    API-->>UI: 返回 Run 标识
    UI->>API: 订阅该 Run 的事件
    Run->>Core: 装配上下文并执行
    loop 按需研究与规划
        Core->>Core: 模型决策、工具调用、读取回执
        Core-->>Run: 记录进度与中间结果
        Run-->>UI: 经 API 推送事件
    end
    opt 需要用户决定
        Core-->>Run: 暂停并保存检查点
        Run-->>UI: 经 API 展示问题
        UI->>API: 提交交互答案
        API->>Run: 校验身份并恢复原 Run
        Run->>Core: 从检查点继续
    end
    Core-->>Run: 答复或工作稿更新
    Run-->>UI: 经 API 返回终态
```

### 执行内核如何做决定

[内核装配](runtime/loop/agent_kernel/__init__.py)使用 LangChain `create_agent` 构造 LangGraph 执行图。模型负责选择下一步，工具能否执行还取决于权限、预算和参数校验。三个中间件分工如下。

1. [AgentStepsMiddleware](runtime/loop/agent_kernel/steps.py)在模型调用前后处理上下文、预算和用量，检查返回结果。
2. [AskInterceptMiddleware](runtime/loop/agent_kernel/ask.py)先拦截 `ask_user`。这样等待用户输入可以保存现场，不会被派发成普通外部请求。
3. [ToolDelegateMiddleware](runtime/loop/agent_kernel/tools.py)将批次结果回填为工具消息，并处理恢复后仍待执行的任务。普通批次可能已在模型返回后的调度阶段执行，不能在工具节点无条件重放。

[技能加载器](prompts/skill_loader.py)按需提供任务说明。[工具发现](runtime/tool_discovery_index.py)帮助模型找到能力。较大的工具响应可以[单独存放](runtime/spill_store.py)，需要细节时通过[回读工具](tools/spill_read.py)取回，避免把每一次完整结果反复送入模型。

### 从研究证据到攻略版本

| 环节 | 输入、约束与输出 |
| --- | --- |
| 研究 | [研究记录](tools/research_records.py)保存实际工具结果。复用时检查[时效](domain/research/freshness.py)和[可用性](domain/research/usability.py)。场馆开放不能证明指定日期有演出。 |
| 行程编辑 | [工作稿工具](tools/working_draft.py)携带需求版本和工作修订号，按活动提交修改。交通测量来自工具观测，不能由模型自行填写。 |
| 衔接检查 | [地点判定](domain/itinerary/place_identity.py)与[耗时校验](domain/itinerary/route_timing.py)检查路线与活动是否匹配。通勤需要 35 分钟而日程仅留 20 分钟时，冲突会反馈给规划过程。 |
| 攻略交付 | [交付条件](orchestration/report_readiness.py)与[报告操作](domain/plan_artifacts/report_operation.py)区分保存结果和达成用户目标。[交付服务](orchestration/report_delivery.py)基于对应版本生成 HTML，保留可回看的报告版本。 |

## 状态与恢复

| 需要解决的问题 | 读取位置 | 何时使用 |
| --- | --- | --- |
| 用户刚才看到了什么 | [对话记录](infrastructure/persistence/transcript_store.py) | 刷新页面、重新打开会话 |
| 这次执行发生过什么 | [事件记录](infrastructure/persistence/event_store.py) | 查询进度、按游标续传 SSE |
| 下一步模型需要知道什么 | [步骤上下文](context/step_context.py)与[模型历史](runtime/loop/model_history.py) | 组合需求、工作稿、摘要和相关证据 |
| 中断时执行到了哪里 | [图状态](runtime/loop/agent_state.py)与[检查点](runtime/checkpoint.py) | 交互恢复或异常恢复 |
| 用户保存的是哪个结果 | [计划](infrastructure/persistence/plan_store.py)与[报告](infrastructure/persistence/report_store.py) | 读取当前报告和历史版本 |

接口均以 `/api/v1` 为前缀。[路由定义](api_v1/routes.py)与[事件编码](api_v1/sse.py)是协议依据。

| 情况 | 客户端动作 |
| --- | --- |
| 刷新或重新进入 | 读取 `GET /threads/{thread_id}/transcript` 与 `GET /threads/{thread_id}/runs/active`，确定当前是否有执行中的任务 |
| 规划事件流断开 | 重新订阅 `GET /runs/{run_id}/events`，使用 `Last-Event-ID` 或 `after_event_id` 续传。断开订阅不代表用户取消执行 |
| 回答追问 | `POST /runs/{run_id}/interactions/{interaction_id}/resume`，沿用原来的执行与交互标识 |
| 主动停止 | `POST /runs/{run_id}/cancel`。需要恢复异常执行时，另有受状态约束的 `POST /runs/{run_id}/recover` |
| 查阅攻略 | `GET /plans` 按计划列出最新保存报告，`GET /plans/{plan_id}/reports` 查看报告版本 |

验证入口：[流断开](tests/api/test_stream_disconnect_authority.py) · [交互恢复](tests/api/test_planning_resume_selection.py) · [检查点](tests/contract/test_checkpoint_resume.py) · [报告交付](tests/contract/test_report_settlement.py)

## 工作稿与报告版本

```mermaid
flowchart LR
    accTitle: 规划中的研究、修订与报告交付
    need["出行条件"] --> draft["活动工作稿"]
    evidence["工具回执"] --> check{"时间与地点<br/>是否匹配"}
    draft --> check
    check -->|冲突| revise["调整活动或询问用户"]
    revise --> draft
    check -->|匹配| ready["交付条件检查"]
    ready -->|请求生成且条件满足| report["保存报告版本"]
    report -->|用户要求修改| draft
```

工作稿更新不会直接改写已交付的 HTML。定位“对话里已改、攻略里未改”时，先核对当前工作修订、生成请求绑定的版本、报告保存结果，最后再检查页面选择的报告版本。

## 本地开发

完整部署见[整站启动](../README.md#快速开始)。单独调试服务时，使用 Python 3.11 和 uv，从仓库根目录运行。先准备 [Django 身份服务](../backend/README.md#本地开发)和 Agent 专用 MySQL 数据库。

```bash
cp -n Agent/.env.example Agent/.env
uv sync --project Agent --locked --group dev
```

根据[配置模板](.env.example)填写模型参数，并通过 `AGENT_DB_HOST`、`AGENT_DB_PORT`、`AGENT_DB_USER`、`AGENT_DB_PASSWORD` 指定状态库连接。库名固定为 `heritage_agent_v1`，不能指向 Django 业务库。数据库参数见[配置读取器](infrastructure/persistence/config.py)。宿主机连接 Compose 中的 MySQL 时使用端口 3307。需要本地向量检索时，在同步命令末尾追加 `--extra knowledge`，并准备[模型和已发布索引](data/README.md)。

```bash
uv run --project Agent --no-sync python -m Agent.bootstrap.dev_server
```

默认监听 8010：[API 文档](http://127.0.0.1:8010/api/v1/docs)、[live](http://127.0.0.1:8010/api/v1/health/live)、[ready](http://127.0.0.1:8010/api/v1/health/ready)。网站登录后进入[工作台](http://127.0.0.1:8000/pages/agent-workbench.html)。健康探针表示服务装配状态，供应方实际调用需单独验证。

## 配置与模型

进程环境优先于 `Agent/.env`，不进行变量插值。切换模型时修改同一组 `LLM_PROVIDER`、`LLM_BASE_URL`、`LLM_MODEL` 与密钥，再重启 Agent。旧配置可放在注释块中，同一键只留一个有效值。厂商默认地址见[模型默认值](core/llm_defaults.py)。

| 配置 | 作用 |
| --- | --- |
| `LLM_ENABLE_THINKING` | 留空用通道默认，0/1 控制支持该参数的模型是否计算思考 |
| `AGENT_STREAM_THINKING` | 控制思考通道是否向前端投影，与模型计算开关独立 |
| `AGENT_DEV_PUBLISHED_CORPUS_ID`、`AGENT_DEV_KNOWLEDGE_PERSIST_DIR`、`AGENT_DEV_KNOWLEDGE_MODEL_PATH` | 显式选择语料、索引目录及嵌入模型；三项同时提供 |
| `NEO4J_*` | 在线图谱读取；在数据库支持权限划分时使用只读账号 |
| `AGENT_DEV_TRAVEL_PROVIDER_FACTORY` | 装配规划及地图、路线、天气能力 |
| `MINIO_*` | 可选：报告 HTML 静默归档到对象存储（按用户/日期/计划分层，审计用；读取仍走 MySQL） |

完整配置以模板和读取器为准。密钥、本地配置、日志与真实对话不提交。

## 知识查询与人工维护

浏览首页、名录、项目详情、地图、资讯、政策和论坛时，点击右下角的悬浮角色即可提问。找到相关资料后，可在回答下展开出处。旅行规划从个人中心进入工作台，需要登录。

问答与规划共用以下查询能力：

- `search_heritage_knowledge`：已发布语料的词面/向量召回、融合、去重及相关性筛选，返回可定位原文。
- `query_heritage_graph`：固定参数化模板，读取项目详情、邻近、地域、类别/级别关联、传承人与师承路径。直线距离不代表车程；历史朝代关联不能直接证明起源年代。
- 规划与报告复用图谱项目接口，不回源业务 MySQL。模型按任务选择能力，Harness 管理权限、预算、执行与证据记录。

复制 [.env.maintenance.example](.env.maintenance.example)为 `Agent/.env.maintenance`，配置业务库 SELECT 账号；需要时覆盖独立 Neo4j 写账号。该文件只由显式维护命令加载。Agent 状态库与业务资料库权限分开管理。

以下命令均在仓库根目录执行，`python` 指 Agent 虚拟环境中的解释器。先预览当前状态：

```powershell
python -m Agent.scripts.sync_heritage_corpus status
python -m Agent.scripts.sync_heritage_graph
python -m Agent.scripts.sync_heritage_graph --reconcile-current
```

以下操作会写入索引或图谱。先核对目标和预览结果，仅执行本次维护所需的一项：

```powershell
python -m Agent.scripts.sync_heritage_corpus sync --apply
python -m Agent.scripts.sync_heritage_graph --apply
python -m Agent.scripts.sync_heritage_graph --reconcile-current --apply
```

语料经校验与索引完成后切换发布指针。普通图谱同步增补事实；`--reconcile-current` 单独清理与当前属性矛盾的导入类别、级别、批次关系，保存预览并在事务内重核，保留人工与历史关系。服务启动和对话不触发导入、清图或重建。

```powershell
python -m Agent.scripts.sync_heritage_corpus evaluate --sample-query "碗碗腔与弦板腔有什么区别"
```

健康检查与检索质量分开验证，题集与复现步骤见[测试说明](tests/README.md)。

## 验证与排障

```powershell
python -m pytest Agent/tests/unit Agent/tests/component Agent/tests/api Agent/tests/contract -q --tb=short -o log_cli=false
```

| 现象 | 先检查 |
| --- | --- |
| 网站连接失败 | Compose 检查 Nginx 路由，独立开发检查 Django 代理，再核对 Agent 就绪状态和登录身份 |
| 模型额度或鉴权失败 | 当前有效模型配置、厂商额度及端点；修改后重启 |
| 知识能力不可用 | 发布指针、collection、本地模型路径、Neo4j 可达性 |
| 成功但证据为空 | 语料覆盖与相关性；先测召回，再查回答模型 |
| 更新后内容仍旧 | 是否实际人工同步/发布；新 Run 会重读，已保存历史记录保持原样 |

进一步阅读：[技能组织](skills/README.md) · [测试说明](tests/README.md) · [知识访问与人工发布契约](docs/v1.0/05-正式规格/知识访问与人工发布契约.md)。

## 授权

本模块用于作品展示。使用范围与例外见[根目录权利声明](../LICENSE)，第三方内容适用各自条款。
