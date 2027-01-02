# 规划任务的执行与恢复

[规划接口](#规划接口) · [执行循环](#执行循环与三个中间件) · [回答追问](#等待用户回答与恢复) · [断线续传](#sse-事件流)

用户关闭页面、回答追问和取消规划是三种不同操作。关闭页面只断开事件订阅，重新连接时可补收进度。回答追问会继续原任务。主动取消则改变任务状态。

## 对象与归属

- **Thread**　一段用户会话。MySQL 的 `threads` 保存归属与状态，`transcript_messages` 保存有序对话。研究记录和需求草稿也归属该会话。

- **Run**　一次用户提交触发的执行，也是状态机和预算边界。保存在 MySQL `runs`。

- **Interaction**　模型通过 `ask_user` 向用户提出的问题批次。挂起时写入 `runs.pending_interaction`，用户提交的答案保存在对话记录中。

- **Event**　Run 内单调编号的事件，用于 SSE 与回放。保存在 MySQL `runtime_events`。

- **Checkpoint**　LangGraph 执行现场与各步骤执行结果。保存在 SQLite（`AGENT_CHECKPOINT_DB`）。

## 规划接口

以下路径均以 `/api/v1` 开头。

- **创建会话**　`POST /threads`

- **读取对话**　`GET /threads/{thread_id}/transcript`

- **提交需求**　`POST /threads/{thread_id}/runs`

  客户端可为一次发送提供小写 UUID 格式的 `request_id`。传输重送应沿用同一标识和相同请求体。通过身份及业务前置检查后，同一用户在同一会话重送时取得原 Run 和当前状态，包括已经失败的 Run，不会再次执行。若原请求尚无法核对或内容冲突，先查询对话进度。明确要求再次执行时使用新标识。未提供标识时沿用每次创建新 Run 的行为。此保证依赖 Run 和原始用户消息的保留，不能替代外部写入本身的幂等与结果核实。

- **接收进度**　`GET /runs/{run_id}/events`

- **回答追问**　`POST /runs/{run_id}/interactions/{interaction_id}/resume`

- **取消任务**　`POST /runs/{run_id}/cancel`

- **接管执行**　`POST /runs/{run_id}/recover`

- **读取工作稿**　`GET /threads/{thread_id}/working-plan`

- **查看规划与报告版本**　`GET /plans`、`GET /plans/{plan_id}/reports`

- **下载攻略**　`GET /artifacts/{artifact_id}/content?download=1`

## Run 生命周期

新建 Run 时，服务按当前对话累计模型步数、工具轮数与交互用量。启用的上限一旦达到，创建请求会被拒绝。新对话重新计数。

![Run 生命周期状态图](../assets/diagrams/runtime/run-states.svg)

更新 Run 状态时会核对当前状态是否符合预期，以免并发操作覆盖彼此。已完成、失败和已取消都是终态。

- **同一 Thread 同时只允许一个活动 Run**。创建 Run 时在 `runs` 表事务内检查“存在非终态 Run 或仍持有执行租约的 Run”，占用时返回 `THREAD_BUSY` 并附带活动 Run 标识。该约束跨进程有效。
- **执行租约**　创建 Run 时，服务将 `execution_token` 与 `queued` 状态一同写入。终态结算后，持有令牌的执行任务在 `finally` 中释放租约。`resume` 在状态切换时换发令牌，`recover` 在文件锁内核验执行现场后换发令牌并保持 `running`。旧令牌无法再推进状态。
- **用户消息先于执行**　`start_run` 先把用户消息追加到转录，再启动后台任务。写入失败时终止本次执行并释放租约。
- **报告任务可前置激活**　带 `report_action` 的 Run 在首个模型步之前由 TaskPolicy 建立报告操作。恢复时会重新绑定未完成操作。

![Harness 运行机制图](../assets/diagrams/runtime/harness.svg)

完成时先保存回复，再结算并投影完成事件。失败和取消按各自状态结算。等待用户时，系统原子保存等待状态与待答问题，用户回答后进入恢复流程。

## 执行循环与三个中间件

运行循环通过 LangChain 的 `create_agent` 构建执行图。模型决定下一步操作，三个中间件负责不同的执行环节。

1. **模型调用**　`AgentStepsMiddleware` 在调用前合并上一批工具结果与用户回答，检查步数、时限和预算。调用后检查输出是否截断，决定进入工具调用、暂停等待还是结束任务。
2. **等待回答**　`AskInterceptMiddleware` 拦截 `ask_user`，通过 `interrupt` 保存当前位置。用户回答后，执行从同一位置返回 `ToolMessage`。
3. **工具结果**　`ToolDelegateMiddleware` 将已经执行的批次结果写回消息。恢复时先核对批次计划和已保存的回执，再调度剩余调用。若此时仍收到 `ask_user`，说明前面的拦截未生效，服务会拒绝执行。

![推理与工具执行循环图](../assets/diagrams/runtime/execution-loop.svg)

### 工具执行与限制

- **批次校验**　执行前检查权限、任务阶段、参数及工具是否已发现。工作稿编辑按顺序执行，后一次编辑基于前一次的成功回执。其他写操作若在同一批次争用互斥范围则会被拒绝。`begin_report_task` 等切换任务的操作先单独执行，成功后按新任务重新确定允许使用的工具。
- **循环检测**　服务在滑动窗口内统计重复的工具调用和失败签名。达到警告阈值时提示模型调整，达到拒绝阈值时拦截调用。
- **执行检查点**　每步的图状态、待执行工具批次与阶段回执保存在 `AGENT_CHECKPOINT_DB`，详见[持久化与状态](persistence.md)。

### 时间试算与提交

`preview_timeline` 接受按原顺序排列的 1 至 100 个时段。每项可指定固定开始、最早开始、最晚结束或与上一项的最小间隔，时间精度为分钟。独立试算须提供时长和首项时间下限。例如下面两项最早可在 09:45 结束。

```json
{"min_gap":5,"slots":[{"at":"09:00","minutes":15},{"minutes":25,"finish_by":"10:00"}]}
```

全局间隔 `min_gap` 与单项 `gap_before` 取较大值，包括固定场次前的间隔。结果中的 `gap_minutes` 是实际间隔，`free_minutes` 是扣除必要间隔后的剩余时间。

试排已有行程时，本轮先用 `read_working_draft` 读取工作版本，再传 `day_index` 和逐项对应的 `slots`。空对象保留原时刻和时长，`flex: true` 允许移动起点。求解器先保证硬约束，再依次最小化移动项数和总位移，最后取字典序最早的起点序列。每项的可行范围独立计算，余量不能累加。无法排下时，返回首处冲突和该段所差的分钟数。该结果不包含未输入的转场，不证明营业、演出或预约状态。

只有可行且产生差异的改稿方案才有 `proposal_id`。执行循环保留本轮最近八个不同方案。用户授权保存后，模型可用 `apply_timeline` 单独提交其中一个。服务核对回执、行程和需求版本、绑定路线时长及领域约束，再原子写入一个版本。估算时长不会写成已确认的交通时长。方案不能跨轮复用，版本变化时需重读重算。试算和提交权限可分别收窄，方案编号本身不授予写权限。

收尾时，首次读稿已存在且需求版本、日期序号、活动标识和缺失字段均能核对的缺口保留为提示。新增缺口、截断的缺口集合或缺少基线时仍执行原有复核。报告就绪检查独立执行。

### 执行预算与终止条件

一次 Run 可以包含多个执行段。普通对话使用 `AGENT_RUN_TOKEN_BUDGET`，进入规划后使用 `AGENT_RUN_PLANNING_TOKEN_BUDGET`，已用额度继续累计。用户回答追问后，以此时 Run 的累计用量作为新段的起点。显式接管中断任务沿用原执行现场。

同一规划段转入报告时，新增的 token 用量受两个上限约束，取规划剩余额度和报告任务额度中的较小值。上限在任务激活时固定，重试不会重复分配。直接启动报告且未激活规划预算时，使用报告任务额度。报告的 `TaskContract` 另行限制工具、模型步数、工具轮数和执行时间，并为保存预留资源。

- **接近上限**　普通对话若预计不足以再完成一轮工具调用和回答，可关闭工具直接作答。规划中会提示剩余时间、额度和已保存版本。报告进入收尾阶段后暂停新的外部研究。
- **截断或超限**　输出被截断时，按任务类型和剩余资源决定是否续写或重试。超过模型步数上限会导致失败。时间或 token 不足时，服务可提前结束并保留已提交的成果。
- **报告已保存**　工具批次结算完毕且保存回执完整时，服务直接返回对应版本的摘要，无需再调用模型。任务结束后还需查看[报告的保存与评估状态](../features/planning.md#如何判断交付结果)。

## 等待用户回答与恢复

模型通过 `ask_user` 提交单题或一批问题。默认每批最多 4 题、每个 Run 最多 16 题，分别由 `AGENT_INTERACTION_MAX_QUESTIONS_PER_BATCH`、`AGENT_INTERACTION_MAX_QUESTIONS_PER_RUN` 控制。单个 Run 最多发起 8 轮交互。

![人机协同与澄清问答时序图](../assets/diagrams/tools/interaction.svg)

### 答案校验与幂等

首次成功提交答案时，`resume` 返回 HTTP 200 和当前 Run 状态，恢复任务在后台继续。显式接管使用 `recover`，成功受理返回 HTTP 202。

- HTTP 层与 Harness 在恢复前校验题号、选项及单选或多选约束。答案结构不合法时返回 422，Run 保持 `waiting_for_user`，用户可以修改后重新提交。
- `acquire_resume` 在同一事务中将 `waiting_for_user` 切换为 `running`，清除待答问题并换发租约。服务随后把答案写入 MySQL 对话记录，尝试同步关联的草稿字段，再启动恢复循环。草稿同步失败不阻断恢复。
- 同一 Run 和 `interaction_id` 已有相同答案记录时，重复提交只返回当前状态。交互已消费后再提交不同答案，返回 `INTERACTION_NOT_FOUND`。
- 恢复后的首个 `before_model` 从服务传入的结构化答案更新 `user_evidence` 和 `interaction_history`。缺失答案时报 `CHECKPOINT_FAILURE`。答案按题目绑定的字段隔离，供后续需求校验使用。
- 回答后，服务把挂起时间加回执行截止时间。等待用户期间不消耗执行时间，已消耗的时间仍计入预算。

### 无法恢复的情况

恢复回答要求 Run 仍在等待这次交互。并发取消、交互与 Run 不匹配或混用两类恢复入口时，服务会拒绝恢复。检查点缺失、归属不符、阶段协议不兼容或找不到对应中断时，执行循环会停止，并报告 `CHECKPOINT_FAILURE` 或 `INVALID_RESUME`。显式接管时，若原执行时限已过，则返回 `RUN_LIMIT_EXCEEDED`。

## 取消、接管、资源释放与启动扫描

接管时，执行循环核对归属、检查点、执行归档与剩余时限。已固化的工具批次、工具节点和模型响应处理阶段可以成为恢复位点。阶段执行记录可用且协议版本匹配时，还允许从 `before_model` 或 `model` 继续。

### 取消

`POST /api/v1/runs/{run_id}/cancel`

幂等。本地活动任务置取消标志并等待循环自然收尾。等待回答的任务标记为 `cancelled` 并补终止事件。非本地持有的运行中 Run 直接乐观迁移为 `cancelled`，由原执行循环回读状态后自行收尾，避免重复发送事件。

### 接管执行

`POST /api/v1/runs/{run_id}/recover`

仅适用于 `running`、无特殊 `run_kind`、启用持久化工具日志且本进程无活动任务的 Run。在文件锁内检查执行现场、换发令牌并从检查点继续。原执行者仍持锁时返回 `THREAD_BUSY`。

### 执行现场清理

`POST /api/v1/runs/{run_id}/retire`

针对已终结 Run，仅清理检查点与中间执行记录。不删除归档、转录、用量事件、报告与执行现场清理台账。缺少持久化记录或归档时拒绝。

### 启动扫描

默认 `AGENT_STARTUP_RECONCILE=report` 只生成扫描报告，保留任务状态。设为 `enforce` 后，服务对确认失去执行者的任务进行清理，将排队任务标为 `cancelled`、执行中任务标为 `failed`，并回收残留租约。

自动执行现场清理任务默认关闭（`AGENT_AUTO_RETIREMENT_ENABLED=0`），仅在异步启动入口启用。Thread 删除的撤销与清理顺序见[持久化与状态](persistence.md)。

## SSE 事件流

Harness 按游标回放并轮询事件表，API 层负责编码和推送。成功时，`done` 事件按唯一键去重。终态已提交但事件缺失时，回放或轮询可补发完成事件或安全的错误提示。跨实例取消后如仍有执行租约，事件流继续接收收尾结果，待释放租约后结束。

服务推送的事件包括 `content_delta`、`thinking_delta`、`status`、`progress`、`tool_call`、`tool_result`、`interaction_request`、`plan_preview`、`plan_committed`、`report_saved`、`model_usage`、`context_status`、`sources`、`error`、`done`。

![事件流推送与断线重连时序图](../assets/diagrams/tools/event-stream.svg)

- `event_id` 在 Run 内从 1 递增。服务优先解析 `Last-Event-ID` 请求头，缺少该头时才读取 `after_event_id` 查询参数。两者都未提供时从 0 开始，只有实际采用的游标非法才返回 422。有效范围为 0 到 `2³¹ − 1` 的整数。
- 例如，浏览器重连时请求头为 `8`，原 URL 仍带 `after_event_id=3`，服务只补发编号大于 8 的事件。
- 断开事件流不等于取消执行。用户取消走独立接口。重连后按游标续传，前端再与转录接口对齐（[frontend/README.md](../../../frontend/README.md)）。
- 每条事件发送前都会复核 Thread 是否处于活动状态，Thread 删除的访问撤销优先于已排队的帧。
- `thinking_delta` 仅在服务启用思考投影（`AGENT_STREAM_THINKING`）时出现，与模型是否计算思考（`LLM_ENABLE_THINKING`）独立。
