# 从出行需求到旅行攻略

[确认需求](#确认出行条件) · [修改工作稿](#修改工作稿) · [行程校验](#研究证据与行程校验) · [攻略版本](#报告生成与版本)

假设用户已经保存两天的计划，又提出「第二天晚一小时出发，第一天不变」。服务需要区分三件事，用户修改了什么条件、哪些活动仍然可行，以及哪一版攻略反映了新安排。

![智能旅行规划工作台局部，展示对话中的攻略卡片与右侧行程时间线](../../../docs/assets/screenshots/agent-workbench.jpg)

## 整体流程

![智能旅行规划业务流程图](../assets/diagrams/planning/journey.svg)

## 确认出行条件

每段会话只有一份需求草稿。完整行程的出发地、旅行天数和交通方式需要用户确认。模型推断的值标为 `inferred`，不能代替确认。明确自理往返时，不再要求出发地和交通方式，但仍需考虑各站之间的接驳。

`time_windows` 表示当天受托安排的整个时段，交通和休息也在其中。只限制某个场馆或活动时，在 `special_requests` 里记下对象和时段，由模型统筹往返与现场时间。

模型调用 `ask_user` 时可一次提出 1 至 4 道题，支持单选、多选和自由填写。模型结合用户原话和回答理解需求，再以带原话引用的命题写入草稿；服务端只校验可核实事实与状态不变量。题干只提供上下文，不能视为用户同意。后续明确否定的内容由模型识别并覆盖早先的推断。

受控点选和整数回答由服务端直接核对。再次使用同一回答时，值和来源须与该回答一致。用户可以在后续回答中改口。日期以发言时的北京时间为准，同一条证据触发的相对调整只执行一次。用户确认先前建议时，模型引用本次确认并提交具体字段、候选值与相符的草稿版本。无法定位有效建议时再澄清。

服务使用 `expected_version` 同步答案。同步失败不阻止任务恢复。节奏和兴趣随受控问答写入偏好。特殊需求默认仅用于本次行程。仅当用户在对应问题中明确表达跨行程偏好，模型标记 `remember=true` 且值与核验的原话片段一致时，才保存该片段。重提旧交互不会替换较新的偏好。新会话把这些偏好作为参考数据，当前用户要求优先。删除来源会话时，回收仍指向该会话的偏好。

规划工具的 `withdraw` 和 `defer` 按字段提交 `{quote, expected_value}`。模型结合对话判断要操作的条件，逐字引用用户原话，并给出该字段的当前值，未设置时填 `null`。服务端核对证据、题目绑定和预期旧值，目标不一致时保留原状态。问答题干和选项用于理解上下文，不能补入引文。比如绑定 `travel_days` 的回答“3”可直接保存为 3 天，引文仍为“3”。未绑定题目的裸数字不能单独作为明确天数的证据。

撤销或暂置只影响当前规划，不删除跨会话偏好。草稿接口以 `requirements` 返回字段条目，`deferred_fields` 单独列出暂置字段。暂置项不重复询问。缺失关键条件仍会限制依赖该条件的操作。需求实质变化后需复核既有行程。仅来源、等值表达或空字段暂置状态变化时，只有原工作稿已对齐上一个需求版本，才可直接同步。

## 修改工作稿

![工作稿与规划版本管理图](../assets/diagrams/planning/versions.svg)

- **出行条件**　`planning_drafts`　记录需求版本 `requirements_version`。

- **行程**　`plan_revisions`　每次保存追加不可变快照。

- **计划**　`plans`　分别指向当前工作稿与最新报告。

- **研究证据**　`thread_research_records`　同一会话内可以跨任务读取。

模型先通过 `read_working_draft` 读取当前安排，再按需要添加、更新、移动、删除或重排活动，也可以替换指定日期的行程。用户手选的非遗项目不能被擅自替换或删除。

提交时核对 `expected_revision_id` 和 `expected_draft_version`。出现 `PLAN_REVISION_CONFLICT` 或 `PLANNING_DRAFT_CONFLICT` 时需要重新读取，避免覆盖较新的修改。保存结果包含新修订号、尚缺的日期、校验问题和相对本次任务初始行程的变更摘要。

## 研究证据与行程校验

只读工具的查询结果按用户、会话、任务、调用标识、工具和查询去重。写入失败时标记 `not_persisted`，任务仍可继续。`read_thread_research` 支持按索引、摘要、正文和字段读取。

- **时效**　天气记录有效期为 24 小时，路线和交通记录为 7 天。路线状态为 `available` 或 `degraded` 时仍需核实适用范围。等待澄清或不可用的结果不能作为测量依据。
- **地点**　核对行政区、同名地点、住宿与交通端点。坐标需要来自指定工具且指向唯一地点。地图将场馆解析为门牌时，可以用本会话中同城同名、门牌一致的唯一地点详情核对。地区中心点无法证明到达场馆入口所需的时间。省略 `route_record_id` 可自动匹配唯一测量，显式传 `null` 则本次不绑定。
- **衔接**　把耗时与实测路线对应，检查跨午夜和下一项的开始时间。班次证据需包含日期、车次和端点。推迟出发后，必须重新判断是否来得及赶车。

服务端根据工作稿、需求版本、交通、住宿和校验问题给出 `delivery_status`。结果分为阻止交付（`blocked`）、等待决定（`needs_decision`）、部分完成（`partial`）和完整（`complete`）。模型不能自行将受阻方案标成可交付。

## 报告生成与版本

![攻略报告局部，展示行程概览、日期信息与每日路线](../../../docs/assets/screenshots/planning-report.jpg)

修改行程会产生新的工作稿修订，旧攻略仍指向原修订。只调整解说时，可在同一份工作稿上生成新版攻略。

1. **固定版本**　`begin_report_task` 校验需求和行程版本、未解决的编辑失败及用途 `purpose`。可执行攻略要求非空 `core_requirements`，并固定模板样式（`professional-handbook` 或 `travel-magazine`）。
2. **编辑章节**　同轮规划与报告共享总额度。报告另有用量和工具限制，不能同时改动行程。`save_travel_report` 可提交全文或基于上一版局部编辑。总览和每天的解说必须完整，住宿、预算、行前清单和确认项按实际资料填写。
3. **核实依据**　固定引用的研究记录版本、事实和坐标。仍需补查或存在冲突时，保留待决定或部分完成状态。
4. **发布与读取**　完整 HTML 上传至 MinIO 并读回校验后，MySQL 保存版本号、操作标识、模板、结构化解说、对象位置及 SHA-256。读取时核对大小与哈希。对象存储不可用时不发布新版。

![旅行报告生成与交付流程图](../assets/diagrams/planning/report.svg)

费用估算可用 `expenses` 保存各项单价范围与数量。两种版式都在渲染时重新计算合计。局部编辑 `budget` 时可传完整分项替换旧值，空数组清除，省略沿用。未提供结构化分项的旧攻略保留文字，系统不会从段落中推算金额。

`complete` 表示通过可检查的结构和事实约束。场次、入场条件、实际价格及解说与时间表的一致性仍需核对。

### 查询与下载入口

- 读取当前工作稿、需求版本与交付状态。

  `GET /api/v1/threads/{thread_id}/working-plan`

- 查询最近报告操作及其结果。

  `GET /api/v1/threads/{thread_id}/report-operations/latest`

- 列出名下每个计划的最新报告。标记报告是否落后于当前工作稿。

  `GET /api/v1/plans`

- 查看一个计划的历史报告版本（历史缺失版本标 `legacy_unassessed`）。

  `GET /api/v1/plans/{plan_id}/reports`

- 读取报告元数据与 HTML 正文。`?download=1` 以附件下载。响应带安全头与脚本哈希 CSP。

  `GET /api/v1/artifacts/{artifact_id}`、`/content`

## 工具与技能

规划会话中实际可用的工具由工具目录按阶段与权限提供，部分工具需先搜索或加载对应技能：

| 类别 | 工具 |
| --- | --- |
| 交互与规划 | `ask_user`、`start_planning`、`update_draft`、`get_favorites` |
| 工作稿 | `read_working_draft`、`replace_itinerary_days`、`add_activities`、`update_activity`、`remove_activities`、`reorder_activities`、`move_activity` |
| 研究 | `read_thread_research`、`internet_search`、`fetch_webpage`、`lookup_travel_location`、`lookup_travel_weather`、`lookup_travel_route`、`lookup_travel_transit`、`amap_maps_*`（高德 MCP 工具） |
| 知识 | `search_heritage_knowledge`、`query_heritage_graph` |
| 报告 | `begin_report_task`、`save_travel_report` |
| 运行辅助 | `search_tools`、`load_skill`、`read_spill`、`read_conversation_history`、`read_execution_history` |

[技能目录](../../skills/README.md)按任务组织。`travel-planning` 负责记录需求与安排行程，`plan-revision` 负责基于最新版本局部修改，`export-preview` 负责攻略生成、保存与报告撰写规格，`heritage-knowledge` 提供非遗事实检索指引。技能按任务组合加载。
