# Agent 运行数据与恢复

[Agent 服务](../README.md) · [配置模板](../.env.example) · [维护命令](../scripts/)

本目录只跟踪说明文件。运行时状态、模型和检索索引由部署环境提供。恢复服务时，先区分可重建的知识资产与只能从备份恢复的用户状态。

| 资产 | 配置 | 恢复条件 |
| --- | --- | --- |
| 本地嵌入模型 | `AGENT_DEV_KNOWLEDGE_MODEL_PATH` | 准备与索引匹配的模型版本 |
| Chroma 索引 | `AGENT_DEV_KNOWLEDGE_PERSIST_DIR` | 需要语料来源、发布记录、嵌入模型与切块配置 |
| 执行检查点 | `AGENT_CHECKPOINT_DB` | 从一致性备份恢复，业务资料无法还原挂起的对话执行状态 |
| 个人偏好 | `AGENT_USER_MEMORY_DB` | 如启用本地持久化，需单独备份并限制访问 |

## 本地路径

以下为从仓库根目录运行时的配置示例。Compose 会将本目录挂载到 Agent 容器，具体覆盖项见[服务配置](../../docker/compose.yaml)。

```dotenv
AGENT_CHECKPOINT_DB=Agent/data/runtime/checkpoint.db
AGENT_DEV_KNOWLEDGE_PERSIST_DIR=Agent/data/knowledge/canonical
AGENT_DEV_KNOWLEDGE_MODEL_PATH=Agent/data/models/bge-small-zh
```

启用知识检索还需配置 `AGENT_DEV_PUBLISHED_CORPUS_ID`。先按[维护指南](../README.md#知识查询与人工维护)核对发布状态，再检查对应集合与模型。仅有空目录或安装了依赖，无法提供检索结果。

## 备份与恢复

- 检查点使用 SQLite。优先采用 SQLite 一致性备份；离线复制前停止写入并核对 WAL 状态，避免遗漏尚未合并到主库的记录。
- 向量索引可根据原始资料重建。重建前保留旧版本及发布信息，在隔离目录中先验证检索效果。历史归档 `legacy/chromadb` 不得用作新索引目录。
- Neo4j 图谱独立存储，复制本目录不会备份图谱。图谱的同步与关系核对需要独立的维护权限。

## 私有基础数据包

基础数据包包含清单、项目记录和媒体文件，独立于 Git 管理。使用 [base_data_pack](../scripts/base_data_pack.py) 前先核对目标库和目录。下面的命令只查看帮助。

```bash
python -m Agent.scripts.base_data_pack --help
python -m Agent.scripts.index_provenance --help
```

- 字段核验注册表：通过 `HERITAGE_VERIFICATION_REGISTRY` 指向私有 JSON；未配置时全部字段
  按未核验降级。注册表/纠正建议集不覆盖当前业务库。
- 实体目录（可选）：`AGENT_KNOWLEDGE_ENTITY_CATALOG` 指向私有实体/别名目录；未配置时
  退化为旧的通用检索语义（不构建主体目录），不影响基础 RAG 可用性。
- 恢复/部署命令（默认 dry-run；显式隔离目标，拒绝 `heritage_db`/`heritage_agent_v1`/当前索引）：
  - `python -m Agent.scripts.base_data_pack validate --pack-dir <pack>`
  - `python -m Agent.scripts.base_data_pack restore-media --pack-dir <pack> --target-media-dir <目标backend/media> --apply`（仅复制缺失文件，不覆盖不同内容）
  - `python -m Agent.scripts.base_data_pack import --pack-dir <pack> --target-database <隔离库> --apply`
  - `python -m Agent.scripts.base_data_pack rebuild-corpus --pack-dir <pack> --kb-database <隔离kb库> --chroma-dir <隔离目录> --corpus-id <id> --apply`
  - `python -m Agent.scripts.base_data_pack verify --pack-dir <pack> --target-database <隔离库> --kb-database <隔离kb库> --chroma-dir <隔离目录> --corpus-id <id> [--neo4j-uri bolt://...]`
  - `python -m Agent.scripts.base_data_pack publish --kb-database <隔离kb库> --chroma-dir <隔离目录> --corpus-id <id> --revision-id <旧ready revision> --apply`（回滚）
  - 媒体文件按包内 `media/` 相对路径复制到目标 `backend/media/`；不要覆盖现有媒体。
- 索引溯源（只读，输出到索引目录之外）：
  `python -m Agent.scripts.index_provenance --persist-dir <索引目录> --collection <集合名> --model-path <BGE模型目录> --output <外部JSON>`
  记录模型文件 SHA256、维度、500/50 切块参数与语料内容校验和；不修改索引。
