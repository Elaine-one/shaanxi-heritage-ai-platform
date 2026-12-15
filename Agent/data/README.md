# Agent/data —— 本地运行数据

本目录存放 **canonical Agent 的本地数据**（模型、索引、运行状态、旧栈存档）。
分类依据是"**这份东西丢了会怎样**"：可重下 / 可重建 / 不可恢复 / 只回查。

`Agent/data/` 由 `.gitignore` 忽略（本地数据资产不随仓库分发）。公开仓库只包含 `Agent/data/README.md`；模型、语料索引、checkpoint、旧库存档等全部保持在本地，部署方按本文件说明自行准备或重建。

## 目录一览

| 目录 | 内容 | 体积 | 丢了会怎样 | 配置键 |
|---|---|---|---|---|
| `models/bge-small-zh/` | 本地 BGE 嵌入模型（CPU 推理） | ~92M | 可重新下载 | `AGENT_DEV_KNOWLEDGE_MODEL_PATH` |
| `knowledge/canonical/` | 已发布语料的向量索引（Chroma，collection `kb-<revision_id>`） | ~2.8M | **可从 heritage_db 重建**（32 文档 / 142 chunk） | `AGENT_DEV_KNOWLEDGE_PERSIST_DIR` |
| `runtime/checkpoint.db` | 挂起 Run 的持久化现场（langgraph checkpointer：`checkpoints` / `writes` 两表） | ~17M | **不可恢复**——挂起的 Run 现场丢失 | `AGENT_CHECKPOINT_DB` |
| `reference/city_coords.json` | 城市经纬度对照表（68 城，`[纬度, 经度]`，本地数据，不入库） | 2.5K | 无代码引用；可按需自行重建 | 暂无 |
| `legacy/` | 旧 Agent 栈数据**存档**（只回查，canonical 不读） | ~16M | 见 [`legacy/README.md`](legacy/README.md) | 无 |

## 配置对应

路径**只在** `Agent/.env` 与 `Agent/.env.example` 里出现，代码零硬编码（改动只需改这两处，改完重启进程生效）：

```
AGENT_CHECKPOINT_DB=Agent/data/runtime/checkpoint.db
AGENT_DEV_KNOWLEDGE_PERSIST_DIR=Agent/data/knowledge/canonical
AGENT_DEV_KNOWLEDGE_MODEL_PATH=Agent/data/models/bge-small-zh
```

相对路径以**仓库根目录**为基准 → 运维命令请从仓库根执行。

## 重建与恢复

| 丢的东西 | 恢复方式 |
|---|---|
| 语料索引 `knowledge/canonical/` | `python -m Agent.scripts.sync_heritage_corpus sync --apply`（走 repair：下架 → 重建索引 → 重新发布，**revision 身份不变**） |
| 图谱（不在此目录，在 Docker Neo4j） | `python -m Agent.scripts.sync_heritage_graph --apply` |
| 嵌入模型 `models/`（若已下载） | 重新获取模型文件到该目录 |
| `runtime/checkpoint.db` | **无法恢复**；重启服务后新的会话会生成新的现场，旧的挂起 Run 需重跑 |

运维命令都在 `Agent/scripts/`（`python -m Agent.scripts.<name>`），**默认只读预览，写入必须显式 `--apply`**；每次运行追加留痕到 `Agent/logs/ops/*.jsonl`。

## 注意事项

- **移动 `runtime/checkpoint.db` 必须连 `-wal` / `-shm` 一起移**。SQLite 靠文件名关联这三个文件，只移主库会损坏挂起现场。（正常关闭一次即会把 WAL 合并进主库并清理这两件套。）
- 新版知识索引持久化目录**不得**等于或位于 `legacy/chromadb` 内——`ChromaVectorIndex` 构造期 fail-closed 拒绝。
- `legacy/chromadb` 是本地历史存档（不属于公开仓库数据边界）。只读守卫测试在**存档存在时**锁定文件集合与字节数，内容变化即判红；本地未保存该存档时测试自动 skip，不阻止干净环境运行测试。
- 本目录除 `README.md` 外均为本地数据，不随公开仓库分发。
