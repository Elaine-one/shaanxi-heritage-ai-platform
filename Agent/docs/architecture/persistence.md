# 规划数据的保存与恢复

[检查点与文件](#sqlite-与文件) · [执行恢复](#run-与恢复的边界) · [备份建议](#备份与恢复建议)

能打开历史对话、能继续未完成的任务、能下载攻略，分别依赖不同的数据。排查时先确定缺失的是哪一种状态。

| 操作 | 需要的数据 |
| --- | --- |
| 查看历史与版本 | MySQL 的对话、行程和报告记录 |
| 从中断处继续 | MySQL 的任务状态和匹配的 SQLite 检查点 |
| 下载攻略 | MySQL 的对象位置和校验信息、MinIO 中的完整 HTML |
| 恢复个性化 | Agent MySQL 的 user_memory_facts 与对应的用户标识 |

![Agent 状态持久化架构图](../assets/diagrams/context/storage.svg)

## Agent MySQL（`heritage_agent_v1`）

数据库名固定为 `heritage_agent_v1`，启动时执行幂等版本化迁移（`schema_migrations`）。按用途分组：

- **会话与转录**　Thread 是访问与归属的根。转录按消息标识保存有序对话。删除 Thread 时清理归档、转录、摘要、研究记录、草稿、事件（保留 `model_usage`）等私有执行数据，报告行保留但撤销访问。

  `threads`、`transcript_messages`

- **执行**　Run 状态机、挂起交互、执行租约与完成事件。事件在 Run 内单调编号。恢复记录保存协调信息和检查点引用，完整执行现场保存在 SQLite。

  `runs`、`runtime_events`、`recovery_checkpoints`、`thread_execution_counters`

- **计划与工作稿**　需求草稿按 Thread 唯一。Plan 聚合保存 `working_revision_id` 与 `latest_report_id` 指针。修订为不可变快照。

  `planning_drafts`、`plans`、`plan_revisions`

- **报告**　报告任务、结构化解说与版本元数据。`artifacts` 保存来源版本、内容哈希与对象位置，新发布版本的正文只存 MinIO。

  `report_operations`、`artifacts`

- **研究记录**　按 Thread 保存带工具执行结果来源的只读研究结果，跨 Run 可复用。

  `thread_research_records`

- **上下文摘要**　会话摘要与摘要头。由转录派生，可重建。

  `conversation_summaries`、`conversation_summary_heads`

- **执行归档**　工具与阶段执行归档，供回看与对账。

  `execution_archive_heads`、`execution_archive_entries`

- **生命周期**　Thread 删除台账与 Run 资源释放记录。记录已证明的删除数量和无法证明的归属。

  `thread_deletions`、`thread_deletion_runs`、`run_retirements`

- **知识治理**　语料、不可变 revision 与唯一发布指针。切块正文与向量不存 MySQL。

  `kb_corpora`、`kb_revisions`、`kb_publications`

数据访问实现集中在 infrastructure/persistence/，跨表更新使用事务和乐观并发条件。业务库与 Agent 库之间没有跨库外键，归属校验由服务层完成。

## SQLite 与文件

### 执行检查点

`AGENT_CHECKPOINT_DB` 指定 SQLite 文件，缺少该配置时服务无法启动。LangGraph 通过 `checkpoints` 和 `writes` 保存执行现场，`<db>.run-locks/` 中的文件锁防止重复执行。

`heritage_tool_receipts` 与 `heritage_stage_receipts` 记录工具和执行步骤的结果。`heritage_retirements` 与 `heritage_thread_purges` 记录资源释放与会话删除进度。

### 用户记忆与临时文件

- **偏好与事实**　Agent MySQL 的 `user_memory_facts` 按用户与事实键存储当前偏好。与会话共用连接池，跨会话、跨进程保留。仅从已确认的偏好输入生成事实，保留来源会话及对应交互或消息标识。新环境不读取或迁移旧的 SQLite 偏好文件。
- 更新同一字段时，版本、内容及来源一起提交。重复投递相同证据不升版本，创建时间更早的延迟写入不能覆盖新值。写入要在事务内锁定来源会话并核对归属。删除一旦撤销会话访问，来源于该会话的偏好即使仍待清理也不可见。清理按用户与当前来源一次删除，不影响被其他会话覆盖的新偏好。
- **长工具结果**　超过默认阈值 12,000 字符的正文写入 `Agent/data/runtime/spill`。模型先看首尾片段，再使用 `locator` 和 `read_spill` 读取内容。删除会话或释放任务资源时一并移除。
- **测试录制**　仅在 `AGENT_REPLAY_MODE=record` 时写入 `Agent/data/runtime/recordings`，默认关闭。

![用户长期记忆管理图](../assets/diagrams/context/memory.svg)

## 对象存储、向量与图谱

- **MinIO**　报告 HTML 正文。MySQL `artifacts` 记录对象位置与 SHA-256。发布时写入后读回校验。未配置 MinIO 时报告发布不可用。

  `MINIO_*`，bucket 默认 `heritage-reports`

- **Chroma**　按 revision 命名的 `kb-<revision_id>` 集合，含切块正文与向量。可从业务库语料重新构建并发布新 revision。旧系统目录 `Agent/data/legacy/chromadb` 被显式拒绝使用。

  `AGENT_KB_PERSIST_DIR`、`AGENT_KB_COLLECTION`（本地开发可用 `AGENT_DEV_*` 三键）

- **Neo4j**　由 `sync_heritage_graph` 从 Django 公开目录快照发布项目、名录认定、地域、人物、机构、场所与资讯关联。在线查询只读，校验发布摘要。

  `NEO4J_URI`、`NEO4J_USER`、`NEO4J_PASSWORD`

- **Redis（Django 侧）**　验证码、登录限流、缓存。不属于 Agent 状态。Agent 只通过 Django 接口校验身份。

  根 `.env` 的 `REDIS_PASSWORD`

## Run 与恢复的边界

MySQL 的恢复记录保存协调信息和引用，SQLite 的 LangGraph 检查点保存当前执行现场。新 Run 重新从对话记录构建消息窗口。同一 Run 恢复时沿用原检查点标识。

- **会话与执行归属在 MySQL**，可以在进程重启后恢复读取。**执行现场在 SQLite**，只有检查点完整且满足恢复条件时才能继续。
- 进程重启不会自动续跑正在执行的 Run。启动时默认只写扫描报告。设置 `AGENT_STARTUP_RECONCILE=enforce` 才把孤儿 Run 落为终态并清理残留租约（[runtime.md](runtime.md)）。
- 挂起等待用户回答的 Run 可以跨进程恢复：回答通过 `interaction_id` 找到 Run，经归属、状态与答案校验后从检查点继续。Ask 恢复会把挂起时间加回 deadline（暂停不计入墙钟），Tool 轮/阶段恢复若原 deadline 已过返回 `RUN_LIMIT_EXCEEDED`（[runtime.md](runtime.md)）。
- `recover` 适用于执行中的普通对话。工具执行结果须已持久化，执行现场须通过校验。模型阶段接管还要求阶段回执和协议版本匹配。等待用户时使用 `resume`。
- `retire` 清理检查点、执行结果与单独写入文件的工具结果，不改归档、转录、用量事件或报告。存在未终结的报告操作时 暂时无法删除会话或释放任务资源。
- 自动清理执行现场默认关闭（`AGENT_AUTO_RETIREMENT_ENABLED=0`，默认阈值 30 天）。候选仅限 `completed`、无执行租约、无待答交互的 Run，失败/取消不能仅按年龄自动回收，需显式人工执行现场清理并走证明路径。执行现场清理不删除长期记忆、报告、转录或业务版本。
- `Agent/scripts/audit_runtime_lifecycle.py` 只读统计 MySQL 偏好数量与失去来源的记录、checkpoint 主文件、WAL/SHM、有效页/空闲页、表占用、锁文件与活跃租约、代表 Run 增量。`--compact-checkpoint --apply` 仅允许停 Agent 后手工压实。`Agent/scripts/reconcile_report_objects.py` 只读对账 MySQL `artifacts` 引用与 MinIO 对象（含历史版本引用、缺失/哈希不符/in-flight/疑似孤立），不删除对象。
- 长期记忆按用户读取并按创建时间及事实键排序，避免超过 500 条时截断新偏好。Thread 删除按 provenance 回收，读取失败降级、删除失败由删除台账记录并可重试。

![检查点与任务恢复机制图](../assets/diagrams/context/recovery.svg)

## Thread 删除与生命周期

Thread 删除先撤销访问，再异步清理各存储。删除进度记录在 `thread_deletions` 台账，任何一步不可证明都会停在 `blocked` 并保留可续做清单。

![账号与规划对话数据生命周期图](../../../docs/assets/diagrams/data/lifecycle.svg)

- 访问撤销以 Thread 状态为准，优先于事件流和接口访问。撤销后报告行仍保留但不可再发现或读取，`model_usage` 事件保留用于结算。
- 清理覆盖执行归档、转录、摘要、研究记录、规划草稿、事件（保留 `model_usage`）、资源释放记录、计数、SQLite 检查点、spill 与录制目录，并按来源回收用户长期记忆。各存储分别在事务中提交删除结果。最终 Run 行删除与 `completed` 台账在另一事务中合并提交。
- 计数只写“已证明删除的行数”，无法证明归属的数量记录在 `unknown_counts`，不会以 0 掩盖。

## 备份与恢复建议

- **MySQL `heritage_agent_v1`**　一致性备份。保存 Thread、Run、计划、报告元数据、研究记录与台账。恢复后检查未终结操作。

- **SQLite 检查点库**　停写后备份或使用 SQLite 一致性备份。与 `heritage_agent_v1` 同时恢复才有意义。单独恢复可能产生归属不一致。

- **MinIO `heritage-reports`**　与 MySQL 同批备份。缺失对应对象时报告读取失败。对象按内容哈希校验。

- **Chroma 索引**　可由语料重建。重建后发布新 revision。不要直接覆盖正在服务的发布目录。

- **Neo4j 图谱**　独立备份或重新同步。同步命令只写图谱，不回写业务库。

- **长期偏好**　随 Agent MySQL 一起备份和恢复，保留来源会话与用户标识的对应关系。
