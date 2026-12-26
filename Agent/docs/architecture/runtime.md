# 执行循环、Ask 与恢复

[架构总览](overview.md) · [上下文与模型](context-and-models.md) · [持久化与状态](persistence.md) · [Agent 说明](../../README.md)

本文说明规划请求在 Agent 内如何成为一次 Run、一次 Run 如何被驱动并中断，以及取消、恢复和事件流如何与持久化状态配合。

## 对象与归属

| 对象 | 含义 | 持久位置 |
| --- | --- | --- |
| Thread | 一段用户会话，包含转录、研究记录与规划草稿 | MySQL `threads`、`transcript_messages` |
| Run | 一次用户提交触发的执行，也是状态机和预算边界 | MySQL `runs` |
| Interaction | 模型通过 `ask_user` 向用户提出的问题批次 | 挂起时写入 `runs.pending_interaction`，答案落转录 |
| Event | Run 内单调编号的事件，用于 SSE 与回放 | MySQL `runtime_events` |
| Checkpoint | LangGraph 执行现场与工具/阶段回执 | SQLite（`AGENT_CHECKPOINT_DB`） |

实现入口：[PersistentHeritageHarness](../../runtime/execution/persistent_harness.py)、[Run 状态定义](../../runtime/execution/states.py)、[事件存储](../../infrastructure/persistence/event_store.py)。

## Run 生命周期

新建 Run 时，服务按当前对话累计模型步数、工具轮数与交互用量。启用的上限一旦达到，创建请求会被拒绝。新对话重新计数。

![Run 生命周期状态图](../assets/diagrams/runtime/run-states.svg)

状态定义在 [states.py](../../runtime/execution/states.py)。状态迁移全部走带期望状态的持久化更新；终态不可再迁移。关键约束：

- **同一 Thread 同时只允许一个活动 Run**。创建 Run 时在 `runs` 表事务内检查“存在非终态 Run 或仍持有执行租约的 Run”（[run_store.py](../../infrastructure/persistence/run_store.py)），占用时返回 `THREAD_BUSY` 并附带活动 Run 标识；该约束跨进程有效。
- **执行租约**。创建 Run 时 `execution_token` 随 `queued` 记录一并写入，同一 Thread 的占用判定同时检查非终态状态或仍存租约。租约由持有执行任务的 `finally` 释放（终态结算本身不改租约）；`resume` 在 `waiting_for_user → running` 原子切换时换取新租约，`recover` 保持 `running` 状态不变、仅在文件锁内校验执行现场后换取新租约；取消或孤儿回收仅在能证明执行站点已废弃或归属明确后回收旧租约。旧令牌无法提交状态变更。
- **用户消息先于执行**。`start_run` 先把用户消息追加到转录，再启动后台执行任务；任一步失败都会把 Run 落为安全终态。
- **报告任务可前置激活**。带 `report_action` 的 Run 在首个模型步之前由 TaskPolicy 建立报告操作；恢复时会重新绑定未完成操作。

![Harness 运行机制图](../assets/diagrams/runtime/harness.svg)

完成时先保存回复，再结算并投影完成事件。失败和取消按各自状态结算。等待用户时，系统原子保存等待状态与待答问题，用户回答后进入恢复流程。

## 执行循环与三个中间件

[ControlledLoop](../../runtime/loop/loop.py) 用 LangChain `create_agent` 构造执行图（[agent_kernel/\_\_init\_\_.py](../../runtime/loop/agent_kernel/__init__.py)），工具 schema 与模型适配由本项目提供，执行图只承载循环推进。三个中间件按注册顺序协作：

1. [AgentStepsMiddleware](../../runtime/loop/agent_kernel/steps.py)：`before_model` 结算上一批工具回执与 Ask 答案、装配上下文；`wrap_model_call` 执行步数/墙钟/预算闸门并调用模型；`after_model` 投影输出、校验截断与任务完成状态、规划工具批次或判定交互挂起。
2. [AskInterceptMiddleware](../../runtime/loop/agent_kernel/ask.py)：在工具节点拦截 `ask_user`，以 `interrupt` 挂起现场；恢复时直接从同一拦截点返回 `ToolMessage`，不再进入后续工具中间件。
3. [ToolDelegateMiddleware](../../runtime/loop/agent_kernel/tools.py)：在工具节点按批计划回填工具消息。普通批次已在 `after_model` 的批规划阶段执行并记录结果；迁移/恢复位点的调度批次在此共享一次并行执行；遇到 `ask_user` 视为装配错误并 fail-closed。

![推理与工具执行循环图](../assets/diagrams/runtime/execution-loop.svg)

执行细节：

- **工具批次由核内批规划器决定**。执行前检查运行级权限、任务阶段和晋升状态；未晋升的延迟工具、参数非法调用、同批互斥的 `mutation_scope` 写操作都会被拒绝并回填可纠正说明。`task_activation` 类工具（如 `begin_report_task`）会串行先行，成功后按新任务契约重算工具面。
- **循环检测**。重复工具指纹和失败签名在滑动窗口内累计，达到阈值先警告，再次触发时拒绝该批调用（[loop_detection.py](../../runtime/middlewares/loop_detection.py)）。
- **截断与收尾**。模型输出因长度截断时按任务类型有限续写；步数超限会导致失败。普通对话预算紧张时可关闭工具，规划任务按剩余时间和工作版本进入保存窗口；报告任务按 TaskContract 的单独预算执行（[report_task_policy.py](../../orchestration/report/report_task_policy.py)）。
- **执行检查点**。每步的图状态、待执行工具批次与阶段回执都会在 `AGENT_CHECKPOINT_DB` 留下记录，见[持久化与状态](persistence.md)。

## Ask 中断与恢复

`ask_user` 是模型向用户提问的唯一入口，支持单题与 1–4 题批量。参数由请求模型约束，服务端再做批量上限与选项校验。

![人机协同与澄清问答时序图](../assets/diagrams/tools/interaction.svg)

### 答案校验与幂等

首次成功提交答案时，`resume` 返回 HTTP 200 和当前 Run 状态，恢复任务在后台继续。显式接管使用 `recover`，成功受理返回 HTTP 202。

- HTTP 层在进入 harness 前校验答案结构（题号配对、选项合法、单选与多选约束）；校验失败返回 422 且 Run 保持 `WAITING_FOR_USER`，可重新提交。面向规划草稿的答案还会经规划侧校验并尝试同步草稿字段，草稿同步失败不阻断恢复。
- harness 在 `acquire_resume` 的同一事务内完成 `waiting_for_user → running`、清除挂起交互、换发新租约；准入后先把用户答案追加到 MySQL Transcript，再在启动恢复循环之前调用准入后回调（仅此时才允许把答案落规划草稿；回调失败降级记录、不阻断恢复也不留下租约占用），最后启动恢复循环。同一 `interaction_id` 的重复提交若答案相同返回幂等结果；已被消费后再次提交不同答案返回 `INTERACTION_NOT_FOUND`。
- 恢复后的第一个模型步（`before_model`）必须从门面注入的恢复答案读取回答，写入 `user_evidence` 与 `interaction_history`（内核不写 Transcript）；缺失时报 `CHECKPOINT_FAILURE`，不会用渲染文本猜测。答案按题目的字段作用域隔离，供后续需求校验使用（[steps.py](../../runtime/loop/agent_kernel/steps.py)）。
- Ask 恢复会把挂起期间经过的时间加回 deadline（`_extend_deadline_over_pause`），暂停时间不计入墙钟预算，也不重置原时间预算（[support.py](../../runtime/loop/support.py)）。

### 无法恢复的情况

以下情况返回 `CHECKPOINT_FAILURE` 或 `INVALID_RESUME`：检查点缺失、已终结或无存活中断；执行归属（`execution_scope`）与当前 Run 不匹配；阶段协议版本不支持；恢复交互与工具轮恢复混用；Run 已不是 `WAITING_FOR_USER` 或已被并发恢复/取消；恢复答案缺失；内存 Harness 的 `recover_run`（仅测试替身使用，恒不支持）。工具轮/阶段恢复时若原执行时限已过，另行返回 `RUN_LIMIT_EXCEEDED`（不能通过恢复重置时间预算）。

## 取消、接管、退休与启动扫描

接管时，执行循环核对归属、检查点、执行归档与剩余时限。已固化的工具批次、工具节点和模型响应处理阶段可以成为恢复位点。阶段回执可用且协议版本匹配时，还允许从 `before_model` 或 `model` 继续。

| 操作 | 入口 | 适用条件与行为 |
| --- | --- | --- |
| 取消 | `POST /api/v1/runs/{run_id}/cancel` | 幂等。本地活动任务置取消标志并等待循环自然收尾；挂起的 Run 落 `cancelled` 并补终止事件；非本地持有的运行中 Run 直接乐观迁移为 `cancelled`，由原执行循环回读状态后自行收尾，不重复投影事件 |
| 接管执行 | `POST /api/v1/runs/{run_id}/recover` | 仅 `running`、无特殊 `run_kind`、工具回执已持久化且本进程无活动任务时可用；在文件锁内检查执行现场、换发令牌并从检查点重入。原执行者仍持锁时返回 `THREAD_BUSY` |
| 退休 | `POST /api/v1/runs/{run_id}/retire` | 针对已终结 Run，仅清理检查点与派生态回执；不删除归档、转录、用量事件、报告与退休台账。缺少持久回执或归档时拒绝 |
| 启动扫描 | 启动期执行（[startup_reconcile.py](../../runtime/execution/startup_reconcile.py)） | 默认 `AGENT_STARTUP_RECONCILE=report`：只生成报告文件、不改状态；`enforce` 时按孤儿策略把 `queued` 落 `cancelled`、`running` 落 `failed` 并清理残留租约 |

自动退休任务默认关闭（`AGENT_AUTO_RETIREMENT_ENABLED=0`），仅在异步启动入口启用。Thread 删除的撤销与清理顺序见[持久化与状态](persistence.md)。

## SSE 事件流

Harness 按游标回放并轮询事件表，API 层负责 SSE 编码和推送。成功结束时，完成事件按唯一键去重。若终态已落库但缺少完成事件，回放或轮询时可补投。

事件类型定义在 [enums.py](../../core/contracts/enums.py)，包括 `content_delta`、`thinking_delta`、`status`、`progress`、`tool_call`、`tool_result`、`interaction_request`、`plan_preview`、`plan_committed`、`report_saved`、`model_usage`、`context_status`、`sources`、`error`、`done`。

![事件流推送与断线重连时序图](../assets/diagrams/tools/event-stream.svg)

- 游标优先取请求头 `Last-Event-ID`，其次取查询参数 `after_event_id`；两者冲突或非法返回 422。`event_id` 在 Run 内从 1 递增，由持久化存储分配。
- 断开事件流不等于取消执行；用户取消走独立接口。重连后按游标续传，前端再与转录接口对齐（[frontend/README.md](../../../frontend/README.md)）。
- 每条事件发送前都会复核 Thread 是否处于活动状态，Thread 删除的访问撤销优先于已排队的帧。
- `thinking_delta` 仅在服务启用思考投影（`AGENT_STREAM_THINKING`）时出现，与模型是否计算思考（`LLM_ENABLE_THINKING`）独立。
