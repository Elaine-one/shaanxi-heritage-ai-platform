# 持久化、状态与恢复

[架构总览](overview.md) · [执行循环](runtime.md) · [上下文与模型](context-and-models.md) · [Agent 数据说明](../../data/README.md)

Agent 的状态分布在多个存储中：对话与执行元数据在 MySQL，执行现场和回执在 SQLite，报告正文在 MinIO，语料向量在 Chroma，图谱在 Neo4j，长期记忆使用独立 SQLite。本文说明每类数据的归属、写入时机与恢复边界。

## 存储归属总览

```mermaid
flowchart LR
    accTitle: Agent 数据的存储归属
    accDescr: 会话、Run、事件、计划、报告元数据、研究与生命周期台账写入 Agent MySQL；LangGraph 执行现场、工具与阶段回执写入 SQLite 检查点库；用户长期记忆写入独立 SQLite；报告 HTML 正文写入 MinIO；语料切块与向量写入 Chroma；非遗关系写入 Neo4j，查询只读。
    subgraph runtime["运行时与领域服务"]
        harness["执行管理<br/>Run 生命周期 · 事件 · 转录"]
        planning["规划、研究与报告<br/>工作稿 · 研究记录 · 报告操作"]
        memory["个性化<br/>用户长期记忆"]
        knowledge["知识检索与同步<br/>语料发布 · 图谱同步"]
    end
    mysql[("MySQL · heritage_agent_v1<br/>线程 · 转录 · 事件 · Run<br/>计划 · 修订 · 报告操作与产物<br/>研究记录 · 归档 · 删除台账")]
    checkpoint[("SQLite · AGENT_CHECKPOINT_DB<br/>LangGraph 现场 · 工具与阶段回执<br/>执行文件锁")]
    memdb[("SQLite · 用户记忆<br/>AGENT_USER_MEMORY_DB 或检查点同目录")]
    minio[("MinIO · heritage-reports<br/>报告 HTML 正文对象")]
    chroma[("Chroma · kb-&lt;revision_id&gt;<br/>语料切块与向量")]
    neo4j[("Neo4j<br/>非遗项目与关系图谱")]
    harness --> mysql
    harness --> checkpoint
    planning --> mysql
    planning --> minio
    memory --> memdb
    knowledge --> mysql
    knowledge --> chroma
    knowledge --> neo4j
```

所有存储均由配置注入，运行时不读取仓库内的真实业务数据。配置键与本地路径见 [Agent 数据说明](../../data/README.md)。

## Agent MySQL（`heritage_agent_v1`）

数据库名固定为 `heritage_agent_v1`，迁移与表结构定义在 [schema.py](../../infrastructure/persistence/schema.py)，启动时执行幂等版本化迁移（`schema_migrations`）。按用途分组：

| 用途 | 主要表 | 说明 |
| --- | --- | --- |
| 会话与转录 | `threads`、`transcript_messages` | Thread 是访问与归属的根；转录按消息标识保存有序对话。删除 Thread 时清理归档、转录、摘要、研究记录、草稿、事件（保留 `model_usage`）等私有执行数据，报告行保留但撤销访问 |
| 执行 | `runs`、`runtime_events`、`recovery_checkpoints`、`thread_execution_counters` | Run 状态机、挂起交互、执行租约与完成事件；事件在 Run 内单调编号；恢复状态只存引用 |
| 计划与工作稿 | `planning_drafts`、`plans`、`plan_revisions` | 需求草稿按 Thread 唯一；Plan 聚合保存 `working_revision_id` 与 `latest_report_id` 指针；修订为不可变快照 |
| 报告 | `report_operations`、`artifacts` | 报告任务操作与版本元数据；`artifacts` 保存来源版本、内容哈希与对象位置，新发布版本的正文只存 MinIO |
| 研究记录 | `thread_research_records` | 按 Thread 保存带工具回执来源的只读研究结果，跨 Run 可复用 |
| 上下文摘要 | `conversation_summaries`、`conversation_summary_heads` | 会话摘要与摘要头；由转录派生，可重建 |
| 执行归档 | `execution_archive_heads`、`execution_archive_entries` | 工具与阶段执行归档，供回看与对账 |
| 生命周期 | `thread_deletions`、`thread_deletion_runs`、`run_retirements` | Thread 删除台账与 Run 退休台账；记录已证明的删除数量和无法证明的归属 |
| 知识治理 | `kb_corpora`、`kb_revisions`、`kb_publications` | 语料、不可变 revision 与唯一发布指针；切块正文与向量不存 MySQL |

数据访问实现集中在 [infrastructure/persistence/](../../infrastructure/persistence/)，跨表更新使用事务和乐观并发条件；业务库与 Agent 库之间没有跨库外键，归属校验由服务层完成。

## SQLite 与文件

| 存储 | 配置 | 内容 | 说明 |
| --- | --- | --- | --- |
| 检查点库 | `AGENT_CHECKPOINT_DB` | LangGraph 的 `checkpoints` / `writes` 表；自建 `heritage_tool_receipts`、`heritage_stage_receipts`、`heritage_retirements`、`heritage_thread_purges`；`<db>.run-locks/` 文件锁 | 执行现场与回执的唯一持久化位置；持久化组合缺少该配置时拒绝启动（[checkpoint.py](../../runtime/checkpointing/checkpoint.py)、[checkpoint_journal.py](../../runtime/checkpointing/checkpoint_journal.py)） |
| 用户长期记忆 | `AGENT_USER_MEMORY_DB`，未设置时位于检查点同目录的 `user-memory.db` | 按用户 namespace 保存的偏好与事实 | 支持按来源 Thread 回收；读取失败按无记忆降级（[sqlite_store.py](../../personalization/sqlite_store.py)） |
| 大结果溢出 | `Agent/data/runtime/spill` | 超过阈值（默认 12000 字符）的工具结果正文 | 模型看到头尾预览与 `locator`，经 `read_spill` 读回；Thread 删除或 Run 退休时清理 |
| 回放录制 | `Agent/data/runtime/recordings` | 仅 `AGENT_REPLAY_MODE=record` 时写入 | 默认关闭；用于受控复现测试 |

## 对象存储、向量与图谱

| 存储 | 归属 | 内容 | 恢复条件 |
| --- | --- | --- | --- |
| MinIO | `MINIO_*`，bucket 默认 `heritage-reports` | 报告 HTML 正文 | MySQL `artifacts` 记录对象位置与 SHA-256；发布时写入后读回校验。未配置 MinIO 时报告发布不可用 |
| Chroma | `AGENT_KB_PERSIST_DIR`、`AGENT_KB_COLLECTION`（本地开发可用 `AGENT_DEV_*` 三键） | 按 revision 命名的 `kb-<revision_id>` 集合，含切块正文与向量 | 可从业务库语料重新构建并发布新 revision；旧系统目录 `Agent/data/legacy/chromadb` 被显式拒绝使用 |
| Neo4j | `NEO4J_URI`、`NEO4J_USER`、`NEO4J_PASSWORD` | 非遗项目、地区、批次、类别、传承人及师承关系 | 由 `sync_heritage_graph` 从业务库只读同步；在线查询只读且排除 `delisted` 节点 |
| Redis（Django 侧） | 根 `.env` 的 `REDIS_PASSWORD` | 验证码、登录限流、缓存 | 不属于 Agent 状态；Agent 只通过 Django 接口校验身份 |

## Run 与恢复的边界

- **会话与执行归属在 MySQL**，可以在进程重启后恢复读取；**执行现场在 SQLite**，只有检查点完整且满足恢复条件时才能继续。
- 进程重启不会自动续跑正在执行的 Run。启动时 [startup_reconcile.py](../../runtime/execution/startup_reconcile.py) 默认只写报告文件；设置 `AGENT_STARTUP_RECONCILE=enforce` 才把孤儿 Run 落为终态并清理残留租约（[runtime.md](runtime.md)）。
- 挂起等待用户回答的 Run 可以跨进程恢复：回答通过 `interaction_id` 找到 Run，经归属、状态与答案校验后从检查点继续；Ask 恢复会把挂起时间加回 deadline（暂停不计入墙钟），Tool 轮/阶段恢复若原 deadline 已过返回 `RUN_LIMIT_EXCEEDED`（[runtime.md](runtime.md)）。
- `recover` 仅用于“Run 为 `running`、工具回执已持久化、原执行者已不在”的持久工具边界接管，不能用于 `waiting_for_user`。
- `retire` 只删除检查点与派生态回执，不改归档、转录、用量事件或报告；存在未终结的报告操作时 Thread 删除与 Run 清理都会阻塞。
- 自动退休默认关闭（`AGENT_AUTO_RETIREMENT_ENABLED=0`，默认阈值 30 天）；候选仅限 `completed`、无执行租约、无待答交互的 Run，失败/取消不能仅按年龄自动回收，需显式人工退休并走证明路径。退休不删除长期记忆、报告、转录或业务版本。
- `Agent/scripts/audit_runtime_lifecycle.py` 只读统计 checkpoint/记忆主文件、WAL/SHM、有效页/空闲页、表占用、锁文件与活跃租约、代表 Run 增量；`--compact-checkpoint --apply` 仅允许停 Agent 后手工压实。`Agent/scripts/reconcile_report_objects.py` 只读对账 MySQL `artifacts` 引用与 MinIO 对象（含历史版本引用、缺失/哈希不符/in-flight/疑似孤立），不删除对象。
- 长期记忆读取分页取全量后再排序，避免超过 500 条时截断新偏好；Thread 删除按 provenance 回收，读取失败降级、删除失败由删除台账记录并可重试。

## Thread 删除与生命周期

Thread 删除先撤销访问，再异步清理各存储；删除进度记录在 `thread_deletions` 台账，任何一步不可证明都会停在 `blocked` 并保留可续做清单。

```mermaid
stateDiagram-v2
    accTitle: Thread 删除阶段
    accDescr: 删除请求先撤销 Thread 访问并写入删除台账，随后排空活动 Run、逐页清理 SQLite 站点与 MySQL 所有者数据。全部步骤完成时 Run 行删除与 completed 台账同事务提交；站点或归属校验失败、活动 Run 未结束、报告操作仍打开或步骤失败时停在 blocked，重试从台账已完成步骤经 draining 续做。
    [*] --> revoked: 撤销访问并写台账
    revoked --> draining: 取消并等待活动 Run
    revoked --> blocked: 站点或归属校验失败
    draining --> cleaning: 站点回执确认 · 逐页清理
    cleaning --> completed: Run 行删除与 completed 台账同事务
    draining --> blocked: Run 仍占用或归属未证明
    cleaning --> blocked: 站点回执冲突或步骤失败
    blocked --> draining: 重试续做
    completed --> [*]
```

- 访问撤销以 Thread 状态为准，优先于事件流和接口访问；撤销后报告行仍保留但不可再发现或读取，`model_usage` 事件保留用于结算。
- 清理覆盖执行归档、转录、摘要、研究记录、规划草稿、事件（保留 `model_usage`）、退休记录、计数、SQLite 站点、spill 与录制目录，并按来源回收用户长期记忆。各 owner 清理在各自事务中逐项提交；最终 Run 行删除与 `completed` 台账在另一事务中合并提交。
- 计数只写“已证明删除的行数”，无法证明归属的数量记录在 `unknown_counts`，不会以 0 掩盖（[thread_deletion.py](../../runtime/lifecycle/thread_deletion.py)）。

## 备份与恢复建议

| 资产 | 建议 | 说明 |
| --- | --- | --- |
| MySQL `heritage_agent_v1` | 一致性备份 | 保存 Thread、Run、计划、报告元数据、研究记录与台账；恢复后检查未终结操作 |
| SQLite 检查点库 | 停写后备份或使用 SQLite 一致性备份 | 与 `heritage_agent_v1` 同时恢复才有意义；单独恢复可能产生归属不一致 |
| MinIO `heritage-reports` | 与 MySQL 同批备份 | 缺失对应对象时报告读取失败；对象按内容哈希校验 |
| Chroma 索引 | 可由语料重建 | 重建后发布新 revision；不要直接覆盖正在服务的发布目录 |
| Neo4j 图谱 | 独立备份或重新同步 | 同步命令只写图谱，不回写业务库 |
| 用户记忆 SQLite | 随 `Agent/data` 绑定目录备份（检查点库所在目录） | 丢失只影响个性化偏好，不阻断会话 |

## 相关源码

- 表结构与迁移：[schema.py](../../infrastructure/persistence/schema.py)、[composition.py](../../infrastructure/persistence/composition.py)、[config.py](../../infrastructure/persistence/config.py)
- 检查点与回执：[checkpoint.py](../../runtime/checkpointing/checkpoint.py)、[checkpoint_journal.py](../../runtime/checkpointing/checkpoint_journal.py)、[spill_store.py](../../runtime/checkpointing/spill_store.py)
- 生命周期：[thread_deletion.py](../../runtime/lifecycle/thread_deletion.py)、[retirement.py](../../runtime/lifecycle/retirement.py)、[startup_reconcile.py](../../runtime/execution/startup_reconcile.py)
- 对象存储与报告：[object_store.py](../../infrastructure/object_store.py)、[report_store.py](../../infrastructure/persistence/report_store.py)、[artifact_store.py](../../infrastructure/persistence/artifact_store.py)
