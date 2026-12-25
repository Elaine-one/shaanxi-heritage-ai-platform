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

```mermaid
stateDiagram-v2
    accTitle: Run 生命周期与合法状态转换
    accDescr: 新 Run 从 queued 进入 running；模型请求交互时进入 waiting_for_user 并在回答后回到 running；终态为 completed、failed 或 cancelled，终态不再迁移。
    [*] --> queued
    queued --> running
    queued --> cancelled
    running --> waiting_for_user
    running --> completed
    running --> failed
    running --> cancelled
    waiting_for_user --> running
    waiting_for_user --> cancelled
    completed --> [*]
    failed --> [*]
    cancelled --> [*]
```

状态定义在 [states.py](../../runtime/execution/states.py)。状态迁移全部走带期望状态的持久化更新；终态不可再迁移。关键约束：

- **同一 Thread 同时只允许一个活动 Run**。创建 Run 时在 `runs` 表事务内检查“存在非终态 Run 或仍持有执行租约的 Run”（[run_store.py](../../infrastructure/persistence/run_store.py)），占用时返回 `THREAD_BUSY` 并附带活动 Run 标识；该约束跨进程有效。
- **执行租约**。创建 Run 时 `execution_token` 随 `queued` 记录一并写入，同一 Thread 的占用判定同时检查非终态状态或仍存租约。租约由持有执行任务的 `finally` 释放（终态结算本身不改租约）；`resume` 在 `waiting_for_user → running` 原子切换时换取新租约，`recover` 保持 `running` 状态不变、仅在文件锁内校验执行现场后换取新租约；取消或孤儿回收仅在能证明执行站点已废弃或归属明确后回收旧租约。旧令牌无法提交状态变更。
- **用户消息先于执行**。`start_run` 先把用户消息追加到转录，再启动后台执行任务；任一步失败都会把 Run 落为安全终态。
- **报告任务可前置激活**。带 `report_action` 的 Run 在首个模型步之前由 TaskPolicy 建立报告操作；恢复时会重新绑定未完成操作。

```mermaid
sequenceDiagram
    accTitle: 创建一次 Run 并订阅事件流
    accDescr: 用户提交需求后，服务校验 Thread 归属并在同一事务中占用 Thread 的执行权，追加消息后启动后台执行；执行过程把事件写入 runtime_events，SSE 路由回放并增量推送，最终以 done 或 error 帧结束。
    participant UI as 规划界面
    participant API as FastAPI 路由
    participant H as PersistentHeritageHarness
    participant DB as MySQL 状态存储
    participant Runner as ControlledLoop
    UI->>API: POST /threads/{thread_id}/runs
    API->>API: 校验会话身份与 Thread 归属
    API->>H: start_run
    H->>DB: create_if_thread_free（单 Run + 租约）
    DB-->>H: queued
    H->>DB: queued → running
    H->>DB: 追加用户消息到转录
    H->>Runner: 后台任务执行
    UI->>API: GET /runs/{run_id}/events
    Runner-->>DB: 写入事件（event_id 递增）
    API-->>UI: SSE 回放与增量推送
    Runner->>H: LoopResult / 异常
    H->>DB: 结算终态并保存可见输出
    API-->>UI: done 或 error 帧
```

## 执行循环与三个中间件

[ControlledLoop](../../runtime/loop/loop.py) 用 LangChain `create_agent` 构造执行图（[agent_kernel/\_\_init\_\_.py](../../runtime/loop/agent_kernel/__init__.py)），工具 schema 与模型适配由本项目提供，执行图只承载循环推进。三个中间件按注册顺序协作：

1. [AgentStepsMiddleware](../../runtime/loop/agent_kernel/steps.py)：`before_model` 结算上一批工具回执与 Ask 答案、装配上下文；`wrap_model_call` 执行步数/墙钟/预算闸门并调用模型；`after_model` 投影输出、校验截断与任务完成状态、规划工具批次或判定交互挂起。
2. [AskInterceptMiddleware](../../runtime/loop/agent_kernel/ask.py)：在工具节点拦截 `ask_user`，以 `interrupt` 挂起现场；恢复时直接从同一拦截点返回 `ToolMessage`，不再进入后续工具中间件。
3. [ToolDelegateMiddleware](../../runtime/loop/agent_kernel/tools.py)：在工具节点按批计划回填工具消息。普通批次已在 `after_model` 的批规划阶段执行并记录结果；迁移/恢复位点的调度批次在此共享一次并行执行；遇到 `ask_user` 视为装配错误并 fail-closed。

```mermaid
flowchart TB
    accTitle: 一次模型步与工具批次的执行顺序
    accDescr: 循环先结算上一批工具回执并准备上下文，然后在步数与预算闸门下调用模型。模型输出由批规划器处理：普通工具批次在 after_model 规划并执行，进入工具节点由 ToolDelegate 回填工具消息；请求交互时进入工具节点由 AskIntercept 挂起检查点，恢复后直接返回工具消息；任务完成或达到收尾条件时结束本轮。
    before["before_model<br/>结算工具回执 / 消费 Ask 答案<br/>装配本步上下文"] --> gates["wrap_model_call<br/>墙钟 · 步数 · 预算 · 归档闸门"]
    gates --> model["模型调用<br/>流式 / 非流式<br/>模型响应"]
    model --> after["after_model<br/>投影正文 · 校验截断与完成状态"]
    after -->|工具调用| plan["批规划<br/>阶段工具面 · 权限 · 互斥 · 循环检测<br/>普通批次执行并记录结果"]
    plan -->|工具节点回填| delegate["ToolDelegate<br/>按批计划回填工具消息<br/>调度批次共享执行"]
    delegate --> before
    after -->|请求交互| ask["AskIntercept<br/>ask_user interrupt 固化检查点"]
    ask -->|恢复：直接返回 ToolMessage| before
    after -->|done / 收尾| finish["Run 终态结算"]
```

执行细节：

- **工具批次由核内批规划器决定**。阶段可用的工具集合是唯一执行权威；未晋升的延迟工具、参数非法调用、同批互斥的 `mutation_scope` 写操作都会被拒绝并回填可纠正说明。`task_activation` 类工具（如 `begin_report_task`）会串行先行，成功后按新任务契约重算工具面。
- **循环检测**。重复工具指纹和失败签名在滑动窗口内累计，达到阈值先警告，再次触发时拒绝该批调用（[loop_detection.py](../../runtime/middlewares/loop_detection.py)）。
- **截断与收尾**。模型输出因长度截断时按任务类型有限续写；步数、墙钟或预算接近上限时先追加收尾提醒并关闭部分工具面；报告任务按 TaskContract 的单独预算执行（[report_task_policy.py](../../orchestration/report/report_task_policy.py)）。
- **执行检查点**。每步的图状态、待执行工具批次与阶段回执都会在 `AGENT_CHECKPOINT_DB` 留下记录，见[持久化与状态](persistence.md)。

## Ask 中断与恢复

`ask_user` 是模型向用户提问的唯一入口，支持单题与 1–4 题批量。参数由请求模型约束，服务端再做批量上限与选项校验。

```mermaid
sequenceDiagram
    accTitle: Ask 挂起与回答恢复
    accDescr: 模型请求交互后，内核校验限额并构造 ask_user 工具调用；AskIntercept 通过 LangGraph interrupt 固化检查点，执行图返回 __interrupt__ 后 harness 才写入 WAITING_FOR_USER 与 pending_interaction，持久化成功后再投影 interaction_request。用户提交答案时，路由校验并完成准入与转录写入，再以 Command(resume) 恢复循环，由下一模型步消费答案。
    participant Model as 模型响应
    participant Kernel as 执行内核
    participant Store as MySQL 与 SQLite 存储
    participant User as 用户与 resume 路由
    Model->>Kernel: 请求交互
    Note over Kernel: 限额检查（默认每批 4 题、每 Run 16 题、最多 8 轮）
    Kernel->>Store: AskIntercept interrupt 固化检查点
    Store-->>Kernel: __interrupt__ → LoopResult(WAITING_FOR_USER)
    Kernel->>Store: Harness 持久化 runs = WAITING_FOR_USER + pending_interaction
    Store-->>User: 持久化成功后投影 interaction_request
    User->>User: 校验归属与答案；POST resume（可同步草稿）
    User->>Store: acquire_resume（waiting → running + 新租约）
    User->>Store: 追加用户答案到 Transcript
    User->>Store: Command(resume=answers) 恢复执行图
    Kernel->>Kernel: before_model 消费答案写入 user_evidence 与 interaction_history
```

### 答案校验与幂等

- HTTP 层在进入 harness 前校验答案结构（题号配对、选项合法、单选与多选约束）；校验失败返回 422 且 Run 保持 `WAITING_FOR_USER`，可重新提交。面向规划草稿的答案还会经规划侧校验并尝试同步草稿字段，草稿同步失败不阻断恢复。
- harness 在 `acquire_resume` 的同一事务内完成 `waiting_for_user → running`、清除挂起交互、换发新租约；准入后先把用户答案追加到 MySQL Transcript，再在启动恢复循环之前调用准入后回调（仅此时才允许把答案落规划草稿；回调失败降级记录、不阻断恢复也不留下租约占用），最后启动恢复循环。同一 `interaction_id` 的重复提交若答案相同返回幂等结果；已被消费后再次提交不同答案返回 `INTERACTION_NOT_FOUND`。
- 恢复后的第一个模型步（`before_model`）必须从门面注入的恢复答案读取回答，写入 `user_evidence` 与 `interaction_history`（内核不写 Transcript）；缺失时报 `CHECKPOINT_FAILURE`，不会用渲染文本猜测。答案按题目的字段作用域隔离，供后续需求校验使用（[steps.py](../../runtime/loop/agent_kernel/steps.py)）。
- Ask 恢复会把挂起期间经过的时间加回 deadline（`_extend_deadline_over_pause`），暂停时间不计入墙钟预算，也不重置原时间预算（[support.py](../../runtime/loop/support.py)）。

### 无法恢复的情况

以下情况返回 `CHECKPOINT_FAILURE` 或 `INVALID_RESUME`：检查点缺失、已终结或无存活中断；执行归属（`execution_scope`）与当前 Run 不匹配；阶段协议版本不支持；恢复交互与工具轮恢复混用；Run 已不是 `WAITING_FOR_USER` 或已被并发恢复/取消；恢复答案缺失；内存 Harness 的 `recover_run`（仅测试替身使用，恒不支持）。工具轮/阶段恢复时若原执行时限已过，另行返回 `RUN_LIMIT_EXCEEDED`（不能通过恢复重置时间预算）。

## 取消、接管、退休与启动扫描

| 操作 | 入口 | 适用条件与行为 |
| --- | --- | --- |
| 取消 | `POST /api/v1/runs/{run_id}/cancel` | 幂等。本地活动任务置取消标志并等待循环自然收尾；挂起的 Run 落 `cancelled` 并补终止事件；非本地持有的运行中 Run 直接乐观迁移为 `cancelled`，由原执行循环回读状态后自行收尾，不重复投影事件 |
| 接管执行 | `POST /api/v1/runs/{run_id}/recover` | 仅 `running`、无特殊 `run_kind`、工具回执已持久化且本进程无活动任务时可用；在文件锁内检查执行现场、换发令牌并从检查点重入。原执行者仍持锁时返回 `THREAD_BUSY` |
| 退休 | `POST /api/v1/runs/{run_id}/retire` | 针对已终结 Run，仅清理检查点与派生态回执；不删除归档、转录、用量事件、报告与退休台账。缺少持久回执或归档时拒绝 |
| 启动扫描 | 启动期执行（[startup_reconcile.py](../../runtime/execution/startup_reconcile.py)） | 默认 `AGENT_STARTUP_RECONCILE=report`：只生成报告文件、不改状态；`enforce` 时按孤儿策略把 `queued` 落 `cancelled`、`running` 落 `failed` 并清理残留租约 |

自动退休任务默认关闭（`AGENT_AUTO_RETIREMENT_ENABLED=0`），仅在异步启动入口启用。Thread 删除的撤销与清理顺序见[持久化与状态](persistence.md)。

## SSE 事件流

事件类型定义在 [enums.py](../../core/contracts/enums.py)，包括 `content_delta`、`thinking_delta`、`status`、`progress`、`tool_call`、`tool_result`、`interaction_request`、`plan_preview`、`plan_committed`、`report_saved`、`model_usage`、`context_status`、`sources`、`error`、`done`。

```mermaid
sequenceDiagram
    accTitle: SSE 事件订阅、续传与心跳
    accDescr: 订阅接口先按游标回放 runtime_events 中的存量事件，再轮询增量直到终态。每条事件以 id、event、data 帧发送；空闲期间约每 20 秒发送注释心跳；遇到 done 或 error 帧、Thread 被删除或 Run 不可达时结束。
    participant UI as 浏览器
    participant API as GET /runs/{id}/events
    participant DB as runtime_events
    UI->>API: 携带 Last-Event-ID 或 after_event_id
    API->>DB: 回放游标之后的存量事件
    loop 未到终态
        DB-->>API: 增量事件
        API-->>UI: id / event / data 帧
        Note over API: 约每 20 秒发送 ": ping" 注释
    end
    API-->>UI: done 或 error 帧后关闭
```

- 游标优先取请求头 `Last-Event-ID`，其次取查询参数 `after_event_id`；两者冲突或非法返回 422。`event_id` 在 Run 内从 1 递增，由持久化存储分配。
- 断开事件流不等于取消执行；用户取消走独立接口。重连后按游标续传，前端再与转录接口对齐（[frontend/README.md](../../../frontend/README.md)）。
- 每条事件发送前都会复核 Thread 是否处于活动状态，Thread 删除的访问撤销优先于已排队的帧。
- `thinking_delta` 仅在服务启用思考投影（`AGENT_STREAM_THINKING`）时出现，与模型是否计算思考（`LLM_ENABLE_THINKING`）独立。
