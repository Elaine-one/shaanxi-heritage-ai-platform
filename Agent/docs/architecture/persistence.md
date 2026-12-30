# 规划数据的保存与恢复

[检查点与文件](#sqlite-与文件) · [执行恢复](#run-与恢复的边界) · [备份建议](#备份与恢复建议)

能打开历史对话、能继续未完成的任务、能下载攻略，分别依赖不同的数据。排查时先确定缺失的是哪一种状态。

| 操作 | 需要的数据 |
| --- | --- |
| 查看历史与版本 | MySQL 的对话、行程和报告记录 |
| 从中断处继续 | MySQL 的任务状态和匹配的 SQLite 检查点 |
| 下载攻略 | MySQL 的对象位置和校验信息、MinIO 中的完整 HTML |
| 恢复个性化 | Agent MySQL 的 `user_memory_facts`、用户标识与有效来源会话 |

![Agent 状态持久化架构图](../assets/diagrams/context/storage.svg)

## Agent MySQL（`heritage_agent_v1`）

服务启动时按 `schema_migrations` 账本应用尚未执行的迁移。下列各表按用途分组。

- **会话与转录**　Thread 是访问与归属的根。转录按消息标识保存有序对话。删除 Thread 时清理归档、转录、摘要、研究记录、草稿、事件（保留 `model_usage`）等私有执行数据，报告行保留但撤销访问。

  `threads`、`transcript_messages`

- **长期偏好**　`user_memory_facts` 按用户与事实键保存现行偏好、版本及来源。跨会话共享，删除来源会话时按归属回收。

- **执行**　Run 状态机、挂起交互、执行租约与完成事件。事件在 Run 内单调编号。当前没有根据 `AGENT_RUN_EVENT_RETENTION_SECONDS` 自动清理事件的任务。恢复记录保存协调信息和检查点引用，完整执行现场保存在 SQLite。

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

数据访问实现集中在 `infrastructure/persistence/`，跨表更新使用事务和乐观并发条件。业务库与 Agent 库之间没有跨库外键，归属校验由服务层完成。

## 长期偏好与来源

服务只从已确认的偏好输入提取事实，保留来源会话及对应交互或消息标识。哪些回答可以跨行程使用，见[确认出行条件](../features/planning.md#确认出行条件)。新环境不读取或迁移旧的 SQLite 偏好文件。

- **写入**　事务内锁定来源会话并核对归属。同一字段的内容、来源与版本一起更新。重复投递相同证据不升版本，迟到的旧证据不会覆盖新偏好。
- **读取**　按用户读取偏好，按创建时间与事实键排序。读取失败时可以不带偏好继续规划。
- **回收**　来源会话一旦撤销访问，对应偏好立即不可见。清理时只删除该用户仍指向该来源的事实，保留后来由其他会话更新的偏好。清理失败由删除台账记录，可重试。

![用户长期记忆管理图](../assets/diagrams/context/memory.svg)

## SQLite 与文件

### 执行检查点

`AGENT_CHECKPOINT_DB` 指定 SQLite 文件，缺少该配置时服务无法启动。LangGraph 通过 `checkpoints` 和 `writes` 保存执行现场，`<db>.run-locks/` 中的文件锁防止重复执行。

`heritage_tool_receipts` 与 `heritage_stage_receipts` 记录工具和执行步骤的结果。`heritage_retirements` 与 `heritage_thread_purges` 记录资源释放与会话删除进度。

### 工具结果与测试录制

- **长工具结果**　超过默认阈值 12,000 字符的正文写入 `Agent/data/runtime/spill`。模型先看首尾片段，再使用 `locator` 和 `read_spill` 读取内容。删除会话或释放任务资源时一并移除。
- **测试录制**　默认关闭。`AGENT_REPLAY_MODE=record` 时，模型与工具记录写入 `AGENT_REPLAY_PATH` 指定的 JSONL 文件。会话删除只处理运行目录 `Agent/data/runtime/recordings` 下对应的会话子目录，另行指定的文件需独立管理。

## 对象存储、向量与图谱

- **MinIO**　报告 HTML 正文。MySQL `artifacts` 记录对象位置与 SHA-256。发布时写入后读回校验。未配置 MinIO 时，常规部署无法发布新版。对象写入后若 MySQL 提交失败，可能留下未引用的文件，可通过[报告对象对账](#运行数据检查)核查。

  `MINIO_*`，bucket 默认 `heritage-reports`

- **Chroma**　按语料版本保存切块正文与向量，集合名为 `kb-<revision_id>`。服务启动时按 MySQL 发布指针加载版本。若快照对应的清单没有匹配版本，导入时创建新版本。若已有匹配的就绪版本但集合损坏，修复时沿用原版本号。

  启动配置及快照要求见[知识服务配置](../features/knowledge.md#依赖与配置)。

- **Neo4j**　由 `sync_heritage_graph` 从 Django 公开目录快照发布项目、名录认定、地域、人物、机构、场所与资讯关联。在线查询只读，校验发布摘要。

  `NEO4J_URI`、`NEO4J_USER`、`NEO4J_PASSWORD`

- **Redis（Django 侧）**　验证码、登录限流、缓存。不属于 Agent 状态。Agent 只通过 Django 接口校验身份。

  根 `.env` 的 `REDIS_PASSWORD`

## Run 与恢复的边界

MySQL 的恢复记录保存协调信息和引用，SQLite 的 LangGraph 检查点保存当前执行现场。新 Run 重新从对话记录构建消息窗口。同一 Run 恢复时沿用原检查点标识。

- **会话与执行归属在 MySQL**，可以在进程重启后恢复读取。**执行现场在 SQLite**，只有检查点完整且满足恢复条件时才能继续。
- 进程重启不会自动续跑。启动扫描默认只生成报告。处理未结束的 Run 时，先核对状态和租约，再选择[接管或清理](runtime.md#取消接管资源释放与启动扫描)。
- `resume` 适用于挂起等待用户回答的 Run。服务按 `interaction_id` 找到待答问题，经归属、状态和答案校验后恢复原检查点。等待时间不计入执行时限。
- `recover` 适用于执行中且满足接管条件的普通对话。服务核验工具日志、归档、执行现场与原时限。模型阶段还要匹配回执和协议版本。已完成的阶段可重放其结果。若回执显示调用已开始但结果不明，服务停止恢复，避免重复调用。
- `retire` 清理检查点、执行结果与单独写入文件的工具结果，不改归档、转录、用量事件或报告。存在未终结的报告操作时暂时无法删除会话或释放任务资源。
- 自动清理执行现场默认关闭（`AGENT_AUTO_RETIREMENT_ENABLED=0`，默认阈值 30 天）。候选仅限 `completed`、无执行租约、无待答交互的 Run。失败或取消的任务需手动请求清理，服务会核验归属及归档。

### 运行数据检查

- [执行现场审计](../../scripts/audit_runtime_lifecycle.py)默认统计 MySQL 偏好及失去来源的记录、SQLite 主文件与日志占用、锁文件和活跃租约。压实检查点库会修改文件，只能在停止 Agent 后手工使用 `--compact-checkpoint --apply`。
- [报告对象对账](../../scripts/reconcile_report_objects.py)对照 `artifacts` 与 MinIO 对象，列出缺失、仍在写入或疑似孤立的对象，支持检查哈希，不删除对象。

![检查点与任务恢复机制图](../assets/diagrams/context/recovery.svg)

## Thread 删除与生命周期

Thread 删除先撤销访问，再异步清理各存储。删除进度记录在 `thread_deletions` 台账，任何一步不可证明都会停在 `blocked` 并保留可续做清单。

![账号与规划对话数据生命周期图](../../../docs/assets/diagrams/data/lifecycle.svg)

- 访问撤销以 Thread 状态为准，优先于事件流和接口访问。撤销后报告行仍保留但不可再发现或读取，`model_usage` 事件保留用于结算。
- 清理覆盖执行归档、转录、摘要、研究记录、规划草稿、事件（保留 `model_usage`）、资源释放记录、计数、SQLite 检查点、spill 与对应会话的录制子目录，并按来源回收用户长期记忆。各存储分别在事务中提交删除结果。最终 Run 行删除与 `completed` 台账在另一事务中合并提交。
- 计数只写“已证明删除的行数”，无法证明归属的数量记录在 `unknown_counts`，不会以 0 掩盖。

## 备份与恢复建议

- **MySQL `heritage_agent_v1`**　对会话、任务、计划、长期偏好、报告元数据、研究记录及台账做一致性备份。恢复时保留用户标识与来源会话的对应关系，检查未终结操作。

- **SQLite 检查点库**　停写后备份或使用 SQLite 一致性备份。与 `heritage_agent_v1` 同时恢复才有意义。单独恢复可能产生归属不一致。

- **MinIO `heritage-reports`**　与 MySQL 同批备份。缺失对应对象时报告读取失败。对象按内容哈希校验。

- **Chroma 索引**　先停止在线 Agent，再按[知识发布流程](../features/knowledge.md#语料维护与发布)修复。若待修复版本正在发布，脚本会先撤销指针，重建集合并校验后重新发布。确认发布成功再启动 Agent。

- **Neo4j 图谱**　独立备份或从同版公开快照重新发布。同步命令只写图谱，不回写业务库。恢复后按[知识服务恢复说明](../features/knowledge.md#恢复后的知识服务)检查语料和图谱。
