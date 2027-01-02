# Agent 本地数据

规划任务在本地保存执行现场和较长的工具结果。站点问答和规划中的语料检索另需本地嵌入模型和已发布的索引。仓库只提供这份说明，以下是按示例配置运行后的目录布局。

```text
Agent/data/
├── runtime/           # 任务状态
│   ├── checkpoint.db  # LangGraph 执行检查点
│   ├── checkpoint.db.run-locks/  # 防止同一任务重复执行的文件锁
│   └── spill/         # 长工具结果
├── models/            # 本地模型
│   └── bge-small-zh/  # 文本向量模型
└── knowledge/         # 检索索引
    └── canonical/     # Chroma 索引
```

## 本地路径

独立运行时，从仓库根目录创建可写的 `Agent/data/runtime/`，在 [Agent 配置](../.env.example)中指定检查点文件。Agent MySQL 记录运行状态、待回答问题和用户偏好，SQLite 保存对应任务的执行现场。恢复任务需要两处记录相互匹配。

```dotenv
AGENT_CHECKPOINT_DB=Agent/data/runtime/checkpoint.db
```

需要语料检索时，先准备完整的本地 BGE 模型目录。加载器会检查 `config.json`、`model.safetensors` 和 `tokenizer.json` 并试编码。首次发布时为语料选择一个固定编号，后续同步沿用该编号，由发布记录指定当前版本。下例适用于独立运行，快照改用本机绝对路径，并在 `backend/.env` 中配置相同的 `AGENT_CATALOG_SNAPSHOT`。

```dotenv
AGENT_CATALOG_SNAPSHOT=/srv/heritage/snapshot/published.json
AGENT_DEV_PUBLISHED_CORPUS_ID=heritage-public-v1
AGENT_DEV_KNOWLEDGE_PERSIST_DIR=Agent/data/knowledge/canonical
AGENT_DEV_KNOWLEDGE_MODEL_PATH=Agent/data/models/bge-small-zh
```

Compose 将 `Agent/data/` 挂载到 `/app/Agent/data/`，另把宿主机 `data/snapshot/` 挂载到 `/catalog/`。Django 写入 `published.json`，Agent 只读。容器配置已经指定快照路径。请确认应用用户能读模型、能写索引和运行目录。只启用图谱时也需要快照，可以省去模型和语料三项配置。

按[知识维护说明](../docs/features/knowledge.md#语料维护与发布)导出公开内容，再分别发布语料和图谱。未准备资料时，语料三项配置整组留空。

## 备份与恢复

| 内容 | 处理方式 |
| --- | --- |
| 对话、用户偏好和攻略 | 配套备份 Agent MySQL 和 MinIO。前者保存会话、版本和可编辑内容，后者保存攻略 HTML 正文 |
| 进行中的任务 | 暂停写入，同期备份 Agent MySQL、SQLite 检查点和 `spill/`。使用 SQLite 一致性备份，避免遗漏尚在 WAL 的变更 |
| 检索索引 | 保留业务来源、模型版本和语料发布记录。恢复原集合时核对 MySQL 指针和分块数。迁往新环境时可从公开快照重建 |
| 项目关系 | 从同一份公开快照重新生成独立图谱 |

检查点和工具结果可能包含用户信息。离线备份应放在容器挂载范围之外，限制访问。业务资料迁移见[目录导入与恢复](../../docs/data-design.md#目录导入与恢复)，需要保留用户和任务时见[整站备份与恢复](../../docker/README.md#整站备份与恢复)。
