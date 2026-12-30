# 从出行需求到旅行攻略

[确认需求](#确认出行条件) · [修改工作稿](#修改工作稿) · [行程校验](#研究证据与行程校验) · [攻略版本](#报告生成与版本)

假设用户已经保存两天的计划，又提出「第二天晚一小时出发，第一天不变」。服务需要区分三件事，用户修改了什么条件、哪些活动仍然可行，以及哪一版攻略反映了新安排。

![智能旅行规划工作台局部，展示对话中的攻略卡片与右侧行程时间线](../../../docs/assets/screenshots/agent-workbench.jpg)

## 整体流程

![智能旅行规划业务流程图](../assets/diagrams/planning/journey.svg)

## 确认出行条件

每段会话最多有一份需求草稿。完整行程的出发地、旅行天数和交通方式需要用户确认。模型推断的值标为 `inferred`，不能代替确认。明确自理往返时，不再要求出发地和交通方式，但仍需考虑各站之间的接驳。

`self_arranged` 可记录往返、餐饮和住宿中的自理事项。`time_windows` 表示当天受托安排的整个时段，交通和休息也在其中。只限制某个场馆或活动时，在 `special_requests` 里记下对象和时段，由模型统筹往返与现场时间。

模型调用 `ask_user` 时默认可一次提出 1 至 4 道题，支持单选、多选和自由填写。模型结合用户原话和回答理解需求，提交带原话引用的需求命题。服务端核对证据、字段取值和版本。题干只提供上下文，不能视为用户同意。后续明确否定的内容由模型识别并覆盖早先的推断。

受控点选和整数回答由服务端直接核对。再次使用同一回答时，值和来源须与该回答一致。用户可以在后续回答中改口。日期以发言时的北京时间为准，同一条证据触发的相对调整只执行一次。用户确认先前建议时，模型引用本次确认并提交具体字段、候选值与相符的草稿版本。无法定位有效建议时再澄清。

服务使用 `expected_version` 同步答案。同步失败不阻止任务恢复。

节奏和兴趣随受控问答写入偏好。特殊需求默认仅用于本次行程。仅当用户在对应问题中明确表达跨行程偏好，模型标记 `remember=true` 且值与核验的原话片段一致时，才保存该片段。重提旧交互不会替换较新的偏好。新会话把这些偏好作为参考数据，当前用户要求优先。删除来源会话时，回收仍指向该会话的偏好。

规划工具的 `withdraw` 和 `defer` 按字段提交 `{quote, expected_value}`。模型结合对话判断要操作的条件，逐字引用用户原话，并给出该字段的当前值，未设置时填 `null`。服务端核对证据、题目绑定和预期旧值，目标不一致时保留原状态。问答题干和选项用于理解上下文，不能补入引文。比如绑定 `travel_days` 的回答“3”可直接保存为 3 天，引文仍为“3”。未绑定题目的裸数字不能单独作为明确天数的证据。

撤销或暂置只影响当前规划，不删除跨会话偏好。草稿接口以 `requirements` 返回字段条目，`deferred_fields` 单独列出暂置字段。暂置项不重复询问。缺失关键条件仍会限制依赖该条件的操作。需求实质变化后需复核既有行程。仅来源、等值表达或空字段暂置状态变化时，只有原工作稿已对齐上一个需求版本，才可直接同步。

## 修改工作稿

![工作稿与规划版本管理图](../assets/diagrams/planning/versions.svg)

- **出行条件**　`planning_drafts`　记录需求版本 `requirements_version`。

- **行程**　`plan_revisions`　每次保存追加不可变快照。

- **计划**　`plans`　分别指向当前工作稿与最新报告。

- **研究证据**　`thread_research_records`　同一会话内可以跨任务读取。

模型先通过 `read_working_draft` 读取当前安排，再按需要添加、更新、移动、删除或重排活动，也可以替换指定日期的行程。用户手选的非遗项目不能被擅自替换或删除。

例如，第二天晚一小时出发会连带推迟两项活动。模型可用一次 `update_activity` 修改主活动，并在 `related_times` 中提交同日其他活动的编号和新开始时间。服务按调整后的整天时间线校验，若时间冲突导致校验失败，整次修改都不保存。

提交时核对 `expected_revision_id` 和 `expected_draft_version`。省略参数时，服务从本会话最近一次读取或保存的结果中取得版本。缺少版本依据时需先读取工作稿或显式提交版本。出现 `PLAN_REVISION_CONFLICT` 或 `PLANNING_DRAFT_CONFLICT` 时，应重新读取，避免覆盖较新的修改。保存结果包含新修订号、尚缺的日期、校验问题和相对本次任务初始行程的变更摘要。

## 研究证据与行程校验

只读工具的查询结果按用户、会话、任务、调用标识、工具和查询去重。写入失败时标记 `not_persisted`，任务仍可继续。`read_thread_research` 支持按索引、摘要、正文和字段读取。

- **来源**　工作稿评估与报告保存都要核对研究记录和工具执行回执。并行查询按同一 Run、工具名与记录编号匹配。缓存命中、补偿事件和无法唯一配对的结果不能证明服务商实际返回了该条记录。
- **时效**　天气记录的有效期为 24 小时，路线和交通记录为 7 天。恢复执行时过期的测量需要重新查询。路线状态为 `available` 或 `degraded` 时仍需核实适用范围。等待澄清或不可用的结果不能作为测量依据。
- **地点**　核对行政区、同名地点、住宿与交通端点。坐标需要来自指定工具且指向唯一地点。地图将场馆解析为门牌时，可以用本会话中同城同名、门牌一致的唯一地点详情核对。地区中心点无法证明到达场馆入口所需的时间。省略 `route_record_id` 可自动匹配唯一测量，显式传 `null` 则本次不绑定。
- **衔接**　检查交通耗时、跨午夜和下一项的开始时间。班次证据需包含日期、车次和端点。未绑定路线的步行段，只有起终点可唯一定位、同方向的测量结果也唯一时，报告才采用该估算。出发推迟后，需要重新核对换乘和场馆开放时段。

工作稿接口在 `delivery.report_readiness` 中返回当前评估，分为受阻（`blocked`）、等待决定（`needs_decision`）、部分完成（`partial`）和完整（`complete`）。`delivery.can_generate_report` 表示能否启动报告任务，包括生成预览。模型不能自行将受阻方案标成可交付。

## 报告生成与版本

![攻略报告局部，展示行程概览、日期信息与每日路线](../../../docs/assets/screenshots/planning-report.jpg)

修改行程会产生新的工作稿修订，旧攻略仍指向原修订。只调整解说时，可在同一份工作稿上生成新版攻略。

1. **固定版本**　`begin_report_task` 校验需求和行程版本、未解决的编辑失败及用途 `purpose`。可执行攻略要求非空 `core_requirements`，并固定模板样式（`professional-handbook` 或 `travel-magazine`）。
2. **编辑章节**　同轮规划与报告[共享额度](../architecture/runtime.md#执行预算与终止条件)。报告期间可按需补查资料，不能改动已冻结的行程。`save_travel_report` 可提交全文或基于上一版局部编辑。总览和每天的解说必须完整，住宿、预算、行前清单和确认项按实际资料填写。
3. **核实依据**　固定引用的研究记录版本、事实和坐标。仍需补查或存在冲突时，保留待决定或部分完成状态。
4. **发布与读取**　发布前再次核对工作稿修订、需求版本和最新报告标识。任一项发生变化时，操作标记为 `superseded`，不发布新版。核对通过后，完整 HTML 上传至 MinIO 并读回校验，MySQL 保存版本号、操作标识、模板、结构化解说、对象位置及 SHA-256。读取时核对大小与哈希。对象存储不可用时不发布新版。

![旅行报告生成与交付流程图](../assets/diagrams/planning/report.svg)

费用估算可用 `expenses` 保存各项单价范围与数量。两种版式都在渲染时重新计算合计。局部编辑 `budget` 时可传完整分项替换旧值，空数组清除，省略沿用。未提供结构化分项的旧攻略保留文字，系统不会从段落中推算金额。

### 如何判断交付结果

例如，第二天改为晚一小时出发，原定的参观时段可能赶不上。报告可以保留当前行程并提示冲突，用户确认调整后再修改工作稿、生成新版。

| 要核对的问题 | 查看位置 | 这个例子中的含义 |
| --- | --- | --- |
| 任务是否结束 | Run 的 `status` | `completed` 表示本次执行结束，还需核对业务结果 |
| 攻略是否保存 | 报告操作的 `status` 和 `artifact_id` | `saved` 且有成果标识，可定位已发布版本 |
| 还有哪些决定 | 报告的 `assessment` 和 `purpose` | `needs_decision` 提示需要确认，意向稿即使 `complete` 仍标为预览 |
| 能否按计划出行 | 同版时间表、解说与行前提醒 | 复核交通、场次、入场条件和实际价格，确认解说与行程一致 |

工具批次结算后，服务根据已保存的报告回执结束任务，行前确认事项也从同一版攻略读取。出行稿通过系统可检查的结构与事实约束时，`assessment` 为 `complete`，报告标签为“出行攻略 · 内容已保存”。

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

  `GET /api/v1/artifacts/{artifact_id}`、`GET /api/v1/artifacts/{artifact_id}/content`

## 工具与技能

规划会话中实际可用的工具取决于服务配置、任务阶段与权限。部分工具需先搜索或加载对应技能。

| 类别 | 工具 |
| --- | --- |
| 交互与规划 | `ask_user`、`start_planning`、`update_draft`、`get_favorites` |
| 工作稿 | `read_working_draft`、`replace_itinerary_days`、`add_activities`、`update_activity`、`remove_activities`、`reorder_activities`、`move_activity` |
| 研究 | `read_thread_research`、`internet_search`、`fetch_webpage`、`lookup_travel_location`、`lookup_travel_weather`、`lookup_travel_route`、`lookup_travel_transit`、`amap_maps_*`（高德 MCP 工具） |
| 知识 | `search_heritage_knowledge`、`query_heritage_graph` |
| 报告 | `begin_report_task`、`save_travel_report` |
| 运行辅助 | `search_tools`、`load_skill`、`read_spill`、`read_conversation_history`、`read_execution_history` |

[技能目录](../../skills/README.md)按任务组织。`travel-planning` 负责记录需求与安排行程，`plan-revision` 负责基于最新版本局部修改，`export-preview` 负责攻略生成、保存与报告撰写规格，`heritage-knowledge` 提供非遗事实检索指引。技能按任务组合加载。
