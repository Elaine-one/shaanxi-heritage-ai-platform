# 智能规划与报告交付

[架构总览](../architecture/overview.md) · [执行循环](../architecture/runtime.md) · [上下文与模型](../architecture/context-and-models.md) · [知识能力](knowledge.md)

智能规划在一次会话中逐步收集出行条件、维护工作稿、调用研究工具并按需生成攻略报告。规划过程由模型决策，程序负责需求来源判定、行程与路线校验、版本并发、报告就绪条件与持久化。本文按一条规划旅程的顺序说明各环节的职责与边界。

![智能旅行规划工作台局部，展示对话中的攻略卡片与右侧行程时间线](../../../docs/assets/screenshots/agent-workbench.jpg)

## 整体流程

```mermaid
flowchart TB
    accTitle: 从需求到攻略版本的规划流程
    accDescr: 用户消息或 Ask 回答形成结构化证据，需求校验与工作稿工具更新草稿并要求用户明确关键条件。满足就绪条件后形成工作稿版本，研究工具回执落库供引用。交付条件检查通过后，报告任务请求生成并保存 HTML 报告版本到对象存储，供用户查看与下载。
    user["用户消息 / Ask 回答"] --> evidence["结构化证据<br/>user_evidence"]
    evidence --> req["需求校验与草稿<br/>planning_drafts"]
    req -->|缺关键条件| ask["Ask 追问或提示补充"]
    ask --> user
    req -->|关键条件齐备| draft["工作稿修订<br/>plan_revisions"]
    research["研究工具回执<br/>thread_research_records"] -->|供引用与校验| draft
    draft -->|调用研究工具| research
    draft --> check{"交付与就绪检查<br/>delivery_status"}
    check -->|条件不足| fix["反馈缺口或询问用户"]
    fix --> draft
    check -->|满足生成条件| reportTask["报告任务<br/>report_operations"]
    reportTask --> save["保存报告<br/>artifacts + MinIO"]
    save --> versions["报告版本与下载<br/>plans.latest_report_id"]
```

## 需求收集与结构化交互

- **需求草稿**。每个 Thread 至多一份规划草稿（`planning_drafts`，按 Thread 唯一），字段、选项与就绪规则定义在 [planning.py](../../domain/planning_draft/planning.py)。必填关键条件为 `departure_location`、`travel_days`、`travel_mode`；只有来自用户明确表达（消息原话或 Ask 选择卡）的关键条件才能令草稿进入 `READY`，模型推断只作 `inferred`，不能单独推动就绪。
- **Ask 结构化问答**。模型通过 `ask_user` 一次提出 1–4 道题（单选、多选或允许自由填写）。服务端在 [planning_interaction.py](../../orchestration/planning_interaction.py) 中校验答案并尝试把字段同步回草稿（携带 `expected_version` 的乐观并发）；支持受控选项、可点选的遗产项目与长期偏好（仅 `pace`、`interests`、`special_requests` 进入用户记忆）。同步失败不阻断 Run 恢复。
- **证据判定**。用户证据以结构化记录（初始消息 + 每次 Ask 的题干与答案）随执行上下文注入；[explicit_input.py](../../domain/planning_draft/explicit_input.py) 与 [time_intent.py](../../domain/planning_draft/time_intent.py) 按字段作用域、时间顺序与最后表达解析，区分明确表达、否定与不支持。题干只作上下文，不当作回答内容；被否定的推断会被清除。
- **需求变更影响**。[requirements_reconcile.py](../../orchestration/requirements_reconcile.py) 判断字段变化是否需要重新核对行程；实质值变化要求用户审阅，来源或等值变化可同步并更新 `requirements_version`。

## 工作稿、修订与研究

| 对象 | 表 | 语义 |
| --- | --- | --- |
| 需求草稿 | `planning_drafts` | 可编辑的出行条件与 `requirements_version` |
| 计划聚合 | `plans` | 只保存 `working_revision_id` 与 `latest_report_id` 指针，不保存内容真相 |
| 工作稿修订 | `plan_revisions` | 不可变快照；每次保存追加新修订并以 CAS 推进 `working_revision_id` |
| 研究记录 | `thread_research_records` | 带工具回执来源的研究结果，按 Thread 保存，跨 Run 可复用 |

- **读取与编辑工具**。`read_working_draft` 返回当前工作稿视图；六个编辑工具 `replace_itinerary_days`、`add_activities`、`update_activity`、`remove_activities`、`reorder_activities`、`move_activity` 按活动提交修改（[working_draft.py](../../tools/working_draft.py)）。每次编辑要求或对齐 `expected_revision_id` 与 `expected_draft_version`，冲突返回 `PLAN_REVISION_CONFLICT` 或 `PLANNING_DRAFT_CONFLICT`，不覆盖并发修改；手选的非遗项目不能被静默替换或删除。
- **回执**。保存成功返回 `saved`、`working_revision_id`、`requirements_version`、`requested_days`、`planned/missing_day_indices`、`delivery`、`findings` 与 `change_summary`（相对本 Run 最早读取基线的增删活动）；过程说明以真实回执为准。
- **研究记录**。只读工具经 `capture_research_tool` 包装后落库（[research_records.py](../../tools/research_records.py)），幂等键由 Thread、用户、Run、调用标识、工具与查询组成；写入失败降级为 `not_persisted` 而不中断执行。`read_thread_research` 支持索引、摘要、正文与字段视图，单条与总量均有读取上限。
- **时效与可用性**。[freshness.py](../../domain/research/freshness.py) 按结果类型设置 TTL（如天气 24 小时、路线与交通 7 天）；[usability.py](../../domain/research/usability.py) 将能力状态为 `available` 或 `degraded` 的路线记录视为事实有效（可按场景用于测量与校验），`needs_clarification`、`unavailable` 等状态不得绑定；坐标证据只接受指定工具且唯一一致的来源。过期、不可用或精度不足的记录在后续检查中被标出，不冒充已验证事实。

### 行程校验

领域规则分布在 [itinerary/](../../domain/itinerary/)：

- **地点身份与位置链**。地名解析、行政区链关系与同名地点冲突由 [place_identity.py](../../domain/itinerary/place_identity.py) 判定；共线活动、住宿与交通端点必须一致。
- **路线与耗时**。[route_timing.py](../../domain/itinerary/route_timing.py) 检查填写的耗时是否绑定同一条已测量路线、是否跨午夜、是否与下一项开始时间冲突；班次证据必须包含车次、日期与端点。
- **交付检查**。[working_plan.py](../../domain/itinerary/working_plan.py) 的 `delivery_status` 是服务端唯一交付判定：综合工作稿是否存在、行程是否为空、需求版本是否变化、必填交通与住宿是否覆盖、地点与时间校验结果，给出 `blocked`、`needs_decision`、`partial` 或 `complete`，并附带缺口与提示列表。模型不能把 `blocked` 宣称为可交付。

## 报告生成与版本

1. **生成请求**。模型调用 `begin_report_task` 创建报告操作（`purpose` 必填；可执行用途要求非空 `core_requirements`），由 [report_delivery.py](../../orchestration/report/report_delivery.py) 激活：校验工作稿与需求版本、确认没有未消解的编辑失败，再固定目标版本与样式（`professional-handbook` 或 `travel-magazine`）。
2. **报告阶段约束**。报告任务拥有独立 TaskContract 预算与工具白名单（[report_task_policy.py](../../orchestration/report/report_task_policy.py)）；报告阶段不能修改工作稿或改变目标版本，失败可重试但受操作标识约束。
3. **生成与保存**。模型调用 `save_travel_report` 提交全文或局部编辑；工具契约要求按 `## 总览`、每日 `### 第 N 天`、`## 住宿`、`## 预算`、`## 出发前清单`、`## 出发前确认` 等章节撰写。服务端解析器硬校验 `## 总览` 非空与 `1..required_days` 的每日解说，其余章节允许为空并继续生成。生成前冻结引用的事实、研究记录版本与坐标证据，局部编辑沿用上一版基线；补查记录或未消解冲突会使结果保持 `needs_decision` 或 `partial`。
4. **发布**。[report_store.py](../../infrastructure/persistence/report_store.py) 在同一逻辑操作中写入内容对象并推进 `plans.latest_report_id`：HTML 写入 MinIO 后读回字节校验，`artifacts` 记录 `report_version`（每个 Plan 递增）、`operation_id`、样式、模板版本与内容 SHA-256；读取正文时校验大小与哈希。未配置 MinIO 时不发布。

![攻略报告局部，展示行程概览、日期信息与每日路线](../../../docs/assets/screenshots/planning-report.jpg)

```mermaid
flowchart TB
    accTitle: 工作稿修订与报告版本的引用关系
    accDescr: 需求草稿记录条件与版本。计划聚合只保存当前工作稿指针和最新报告指针，每次修改追加不可变的工作稿修订。报告操作绑定工作稿修订与需求版本，保存后生成报告版本与对象存储中的 HTML 正文；历史版本仍可读取。
    draft["planning_drafts<br/>requirements_version"] -->|保存条件| rev["plan_revisions（不可变）<br/>working revision"]
    rev --> plan["plans<br/>working_revision_id · latest_report_id"]
    plan -->|begin_report_task 固定版本| op["report_operations<br/>operation_id · 目标 revision"]
    op -->|save_travel_report 发布| artifact["artifacts<br/>report_version · SHA-256 · object key"]
    artifact --> body["MinIO 对象<br/>HTML 正文"]
    artifact --> plan
    plan -->|历史版本| old["旧 artifacts 仍可读取"]
```

### 查询与下载入口

| 入口 | 用途 |
| --- | --- |
| `GET /api/v1/threads/{thread_id}/working-plan` | 读取当前工作稿、需求版本与交付状态 |
| `GET /api/v1/threads/{thread_id}/report-operations/latest` | 查询最近报告操作及其结果 |
| `GET /api/v1/plans` | 列出名下每个计划的最新报告；标记报告是否落后于当前工作稿 |
| `GET /api/v1/plans/{plan_id}/reports` | 查看一个计划的历史报告版本（历史缺失版本标 `legacy_unassessed`） |
| `GET /api/v1/artifacts/{artifact_id}`、`/content` | 读取报告元数据与 HTML 正文；`?download=1` 以附件下载；响应带安全头与脚本哈希 CSP |

## 工具与技能

规划会话中实际可用的工具由工具目录按阶段与权限提供，延迟工具需先经发现或技能加载晋升：

| 类别 | 工具 |
| --- | --- |
| 交互与规划 | `ask_user`、`start_planning`、`update_draft`、`get_favorites` |
| 工作稿 | `read_working_draft`、`replace_itinerary_days`、`add_activities`、`update_activity`、`remove_activities`、`reorder_activities`、`move_activity` |
| 研究 | `read_thread_research`、`internet_search`、`fetch_webpage`、`lookup_travel_location`、`lookup_travel_weather`、`lookup_travel_route`、`lookup_travel_transit`、`amap_maps_*`（高德 MCP 薄工具） |
| 知识 | `search_heritage_knowledge`、`query_heritage_graph` |
| 报告 | `begin_report_task`、`save_travel_report` |
| 运行辅助 | `search_tools`、`load_skill`、`read_spill`、`read_conversation_history`、`read_execution_history` |

对应技能见 [skills/README.md](../../skills/README.md)：`travel-planning` 负责需求落稿与统一活动，`plan-revision` 负责基于最新版本局部修改，`export-preview` 负责攻略生成、保存与报告撰写规格，`heritage-knowledge` 提供非遗事实检索指引；技能按任务组合加载。

## 相关源码

- 工作稿与编辑：[working_draft.py](../../tools/working_draft.py)、[activity_plan.py](../../domain/itinerary/activity_plan.py)、[working_plan.py](../../domain/itinerary/working_plan.py)、[place_identity.py](../../domain/itinerary/place_identity.py)、[route_timing.py](../../domain/itinerary/route_timing.py)
- 需求与交互：[planning.py](../../domain/planning_draft/planning.py)、[explicit_input.py](../../domain/planning_draft/explicit_input.py)、[time_intent.py](../../domain/planning_draft/time_intent.py)、[planning_interaction.py](../../orchestration/planning_interaction.py)、[requirements_reconcile.py](../../orchestration/requirements_reconcile.py)
- 研究报告：[report_delivery.py](../../orchestration/report/report_delivery.py)、[report_readiness.py](../../orchestration/report/report_readiness.py)、[report_task_policy.py](../../orchestration/report/report_task_policy.py)、[simplified_report.py](../../orchestration/report/simplified_report.py)、[professional_report.py](../../orchestration/report/professional_report.py)、[magazine_report.py](../../orchestration/report/magazine_report.py)
- 存储：[plan_store.py](../../infrastructure/persistence/plan_store.py)、[planning_store.py](../../infrastructure/persistence/planning_store.py)、[report_store.py](../../infrastructure/persistence/report_store.py)、[artifact_store.py](../../infrastructure/persistence/artifact_store.py)、[research_store.py](../../infrastructure/persistence/research_store.py)
