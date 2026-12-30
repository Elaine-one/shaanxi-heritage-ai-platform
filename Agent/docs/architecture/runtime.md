# 规划任务的执行与恢复

[规划接口](#规划接口) · [执行循环](#执行循环与三个中间件) · [回答追问](#等待用户回答与恢复) · [断线续传](#sse-事件流)

用户关闭页面、回答追问和取消规划是三种不同操作。关闭页面只断开事件订阅，重新连接时可补收进度。回答追问会继续原任务。主动取消则改变任务状态。

## 对象与归属

- **Thread**　一段用户会话，包含转录、研究记录与规划草稿。保存在 MySQL `threads`、`transcript_messages`。

- **Run**　一次用户提交触发的执行，也是状态机和预算边界。保存在 MySQL `runs`。

- **Interaction**　模型通过 `ask_user` 向用户提出的问题批次。保存在 挂起时写入 `runs.pending_interaction`，答案落转录。

- **Event**　Run 内单调编号的事件，用于 SSE 与回放。保存在 MySQL `runtime_events`。

- **Checkpoint**　LangGraph 执行现场与各步骤执行结果。保存在 SQLite（`AGENT_CHECKPOINT_DB`）。

## 规划接口

以下路径均以 `/api/v1` 开头。

- **创建会话**　`POST /threads`

- **读取对话**　`GET /threads/{thread_id}/transcript`

- **提交需求**　`POST /threads/{thread_id}/runs`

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

状态迁移全部走带期望状态的持久化更新。终态不可再迁移。关键约束：

- **同一 Thread 同时只允许一个活动 Run**。创建 Run 时在 `runs` 表事务内检查“存在非终态 Run 或仍持有执行租约的 Run”，占用时返回 `THREAD_BUSY` 并附带活动 Run 标识。该约束跨进程有效。
- **执行租约**。创建 Run 时 `execution_token` 随 `queued` 记录一并写入，同一 Thread 的占用判定同时检查非终态状态或仍存租约。租约由持有执行任务的 `finally` 释放（终态结算本身不改租约）。`resume` 在 `waiting_for_user → running` 原子切换时换取新租约，`recover` 保持 `running` 状态不变、仅在文件锁内校验执行现场后换取新租约。取消或孤儿回收仅在能证明执行站点已废弃或归属明确后回收旧租约。旧令牌无法提交状态变更。
- **用户消息先于执行**。`start_run` 先把用户消息追加到转录，再启动后台执行任务。任一步失败都会把 Run 落为安全终态。
- **报告任务可前置激活**。带 `report_action` 的 Run 在首个模型步之前由 TaskPolicy 建立报告操作。恢复时会重新绑定未完成操作。

![Harness 运行机制图](../assets/diagrams/runtime/harness.svg)

完成时先保存回复，再结算并投影完成事件。失败和取消按各自状态结算。等待用户时，系统原子保存等待状态与待答问题，用户回答后进入恢复流程。

## 执行循环与三个中间件

运行循环通过 LangChain 的 `create_agent` 构建执行图。模型决定下一步操作，三个中间件负责不同的执行环节。

1. **模型调用**　`AgentStepsMiddleware` 在调用前合并上一批工具结果与用户回答，检查步数、时限和预算。调用后检查输出是否截断，决定进入工具调用、暂停等待还是结束任务。
2. **等待回答**　`AskInterceptMiddleware` 拦截 `ask_user`，通过 `interrupt` 保存当前位置。用户回答后，执行从同一位置返回 `ToolMessage`。
3. **工具结果**　`ToolDelegateMiddleware` 将已经执行的批次结果写回消息。恢复时仍需调度的批次只并行执行一次。若此时仍收到 `ask_user`，说明前面的拦截未生效，服务会拒绝执行。

![推理与工具执行循环图](../assets/diagrams/runtime/execution-loop.svg)

### 工具执行与限制

- **批次校验**　执行前检查权限、任务阶段、参数及工具是否已发现。同一批次中作用范围互斥的写入会被拒绝。`begin_report_task` 等切换任务的操作先单独执行，成功后按新任务重新确定允许使用的工具。
- **循环检测**。重复工具指纹和失败签名在滑动窗口内累计，达到阈值先警告，再次触发时拒绝该批调用。
- **截断与收尾**。模型输出因长度截断时按任务类型有限续写。步数超限会导致失败。规划时向模型提示剩余时间、额度和已保存版本。预算不足以继续一轮时可关闭工具。报告任务按 TaskContract 限定可用工具和收尾预留，同轮规划与报告共享总额度。
- **执行检查点**。每步的图状态、待执行工具批次与阶段执行记录都会在 `AGENT_CHECKPOINT_DB` 留下记录，见[持久化与状态](persistence.md)。

## 等待用户回答与恢复

`ask_user` 是模型向用户提问的唯一入口，支持单题与 1–4 题批量。参数由请求模型约束，服务端再做批量上限与选项校验。

![人机协同与澄清问答时序图](../assets/diagrams/tools/interaction.svg)

### 答案校验与幂等

首次成功提交答案时，`resume` 返回 HTTP 200 和当前 Run 状态，恢复任务在后台继续。显式接管使用 `recover`，成功受理返回 HTTP 202。

- HTTP 层在进入 harness 前校验答案结构（题号配对、选项合法、单选与多选约束）。校验失败返回 422 且 Run 保持 `WAITING_FOR_USER`，可重新提交。面向规划草稿的答案还会经规划侧校验并尝试同步草稿字段，草稿同步失败不阻断恢复。
- harness 在 `acquire_resume` 的同一事务内完成 `waiting_for_user → running`、清除挂起交互、换发新租约。准入后先把用户答案追加到 MySQL Transcript，再在启动恢复循环之前调用准入后回调（仅此时才允许把答案落规划草稿。回调失败降级记录、不阻断恢复也不留下租约占用），最后启动恢复循环。同一 `interaction_id` 的重复提交若答案相同返回幂等结果。已被消费后再次提交不同答案返回 `INTERACTION_NOT_FOUND`。
- 恢复后的第一个模型步（`before_model`）必须从服务传入的恢复答案读取回答，写入 `user_evidence` 与 `interaction_history`（内核不写 Transcript）。缺失时报 `CHECKPOINT_FAILURE`，不会用渲染文本猜测。答案按题目的字段作用域隔离，供后续需求校验使用。
- Ask 恢复会把挂起期间经过的时间加回 deadline（`_extend_deadline_over_pause`），暂停时间不计入墙钟预算，也不重置原时间预算。

### 无法恢复的情况

以下情况返回 `CHECKPOINT_FAILURE` 或 `INVALID_RESUME`：检查点缺失、已终结或无存活中断。执行归属（`execution_scope`）与当前 Run 不匹配。阶段协议版本不支持。恢复交互与工具轮恢复混用。Run 已不是 `WAITING_FOR_USER` 或已被并发恢复/取消。恢复答案缺失。内存 Harness 的 `recover_run`（仅测试替身使用，恒不支持）。工具轮/阶段恢复时若原执行时限已过，另行返回 `RUN_LIMIT_EXCEEDED`（不能通过恢复重置时间预算）。

## 取消、接管、资源释放与启动扫描

接管时，执行循环核对归属、检查点、执行归档与剩余时限。已固化的工具批次、工具节点和模型响应处理阶段可以成为恢复位点。阶段执行记录可用且协议版本匹配时，还允许从 `before_model` 或 `model` 继续。

### 取消

`POST /api/v1/runs/{run_id}/cancel`

幂等。本地活动任务置取消标志并等待循环自然收尾。等待回答的任务标记为 `cancelled` 并补终止事件。非本地持有的运行中 Run 直接乐观迁移为 `cancelled`，由原执行循环回读状态后自行收尾，避免重复发送事件。

### 接管执行

`POST /api/v1/runs/{run_id}/recover`

仅 `running`、无特殊 `run_kind`、工具执行结果已持久化且本进程无活动任务时可用。在文件锁内检查执行现场、换发令牌并从检查点重入。原执行者仍持锁时返回 `THREAD_BUSY`。

### 执行现场清理

`POST /api/v1/runs/{run_id}/retire`

针对已终结 Run，仅清理检查点与中间执行记录。不删除归档、转录、用量事件、报告与执行现场清理台账。缺少持久化记录或归档时拒绝。

### 启动扫描

启动期执行

默认 `AGENT_STARTUP_RECONCILE=report`：只生成报告文件、不改状态。`enforce` 时按孤儿策略把 `queued` 落 `cancelled`、`running` 落 `failed` 并清理残留租约。

自动执行现场清理任务默认关闭（`AGENT_AUTO_RETIREMENT_ENABLED=0`），仅在异步启动入口启用。Thread 删除的撤销与清理顺序见[持久化与状态](persistence.md)。

## SSE 事件流

Harness 按游标回放并轮询事件表，API 层负责 SSE 编码和推送。成功结束时，完成事件按唯一键去重。若终态已保存但缺少完成事件，回放或轮询时可补投。

服务推送的事件包括 `content_delta`、`thinking_delta`、`status`、`progress`、`tool_call`、`tool_result`、`interaction_request`、`plan_preview`、`plan_committed`、`report_saved`、`model_usage`、`context_status`、`sources`、`error`、`done`。

![事件流推送与断线重连时序图](../assets/diagrams/tools/event-stream.svg)

- 游标优先取请求头 `Last-Event-ID`，其次取查询参数 `after_event_id`。两者冲突或非法返回 422。`event_id` 在 Run 内从 1 递增，由持久化存储分配。
- 断开事件流不等于取消执行。用户取消走独立接口。重连后按游标续传，前端再与转录接口对齐（[frontend/README.md](../../../frontend/README.md)）。
- 每条事件发送前都会复核 Thread 是否处于活动状态，Thread 删除的访问撤销优先于已排队的帧。
- `thinking_delta` 仅在服务启用思考投影（`AGENT_STREAM_THINKING`）时出现，与模型是否计算思考（`LLM_ENABLE_THINKING`）独立。
