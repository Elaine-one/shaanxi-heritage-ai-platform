# Agent 本地数据

运行中的任务需要可写的检查点文件。启用资料检索后，还需要本地嵌入模型和已发布的向量索引。仓库只提供这份说明，下图展示按示例配置运行后的布局。

```text
Agent/data/
├── runtime/           # 任务状态
│   ├── checkpoint.db  # 执行检查点
│   └── spill/         # 长工具结果
├── models/            # 本地模型
│   └── bge-small-zh/  # 文本向量模型
└── knowledge/         # 检索索引
    └── canonical/     # Chroma索引
```

## 本地路径

从仓库根目录启动时，先在 `Agent/.env` 中指定检查点文件。用户长期偏好由 Agent MySQL 管理，无需额外文件。

```dotenv
AGENT_CHECKPOINT_DB=Agent/data/runtime/checkpoint.db
```

**需要按非遗资料回答问题时**，先准备模型、从 Django 导出快照，再按[维护说明](../docs/features/knowledge.md#语料维护与发布)发布索引。启用图谱也需要同一份快照。按当前环境填写路径和实际发布的语料编号。仅创建空目录无法提供检索结果。

```dotenv
AGENT_CATALOG_SNAPSHOT=/srv/heritage/snapshot/published.json
AGENT_DEV_PUBLISHED_CORPUS_ID=heritage-public-v1
AGENT_DEV_KNOWLEDGE_PERSIST_DIR=Agent/data/knowledge/canonical
AGENT_DEV_KNOWLEDGE_MODEL_PATH=Agent/data/models/bge-small-zh
```

## 备份与恢复

| 内容 | 处理方式 |
| --- | --- |
| 用户偏好 | 随 Agent MySQL 一起备份 |
| 任务进度 | 使用 SQLite 一致性备份。直接复制前停止写入并合并日志 |
| 检索索引 | 保留原始语料、模型版本和发布记录。在独立目录重建并验证后再切换 |
| 对话和攻略 | 配套备份 MySQL 与 MinIO，分别保存版本信息和 HTML 正文 |
| 项目关系 | 从当前 Django 公开快照重新生成独立图谱 |

Compose 将本目录挂载给服务容器。离线备份应放在挂载范围之外。[业务目录](../../docs/data-design.md)与用户会话分别管理。
