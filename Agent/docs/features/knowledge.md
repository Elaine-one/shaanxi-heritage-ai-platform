# 非遗知识检索与发布

[站点问答](#站点问答) · [图谱查询](#图谱查询) · [语料发布](#语料维护与发布) · [维护配置](#维护命令配置)

「安塞腰鼓有什么特点」需要可引用的文字资料。「同地区还有哪些项目」需要项目之间的关系。站点问答直接检索公开语料，规划助手则可以按需要选择语料检索或图谱查询。两者都无法仅凭项目档案确认某一天的场次和余票。

## 站点问答

<p align="center">
  <img src="../../../docs/assets/screenshots/knowledge-assistant.jpg" alt="悬浮非遗问答面板局部，展示对安塞腰鼓表演形式的回答、引用标记与出处入口" width="420">
</p>

`POST /api/v1/knowledge/answer` 接受最长 500 字符的问题和最近三轮问答，无需登录。只有追问包含指代或缺少主体时，服务才会把上一轮问题补入检索词。

![非遗知识检索与问答流程图](../assets/diagrams/knowledge/answer.svg)

服务最多选取 3 条 `scope=public` 的证据。模型首先声明回答状态，服务校验后再返回正文。

| 状态 | 页面含义 | 来源 |
| --- | --- | --- |
| `answered` | 公开资料支持回答 | 编号、标题、摘要与项目标识 |
| `not_found` | 现有资料不足以判断，项目或活动仍可能存在 | 无 |
| `conversation` | 普通对话 | 无 |

**请求限制**　单进程并发达到 2、60 秒内达到 6 次或一小时内达到 30 次，返回 429 和 `KNOWLEDGE_RATE_LIMITED`。任务上限 90 秒，Nginx 代理超时 300 秒，独立开发的 Django 非流式代理读取超时 100 秒。

**输出限制**　输入预算 12,000 tokens，输出预算 3,264 tokens，正文最长 3,200 字符。非法或超长状态行记为 `invalid_answer`。检索和模型故障应作为错误处理，不能归为资料不足。

### 本地请求示例

服务启用知识检索后，可发送以下请求。此操作可能产生模型费用。

```bash
curl -s http://127.0.0.1:8010/api/v1/knowledge/answer \
  -H 'Content-Type: application/json' \
  -d '{"question":"安塞腰鼓有哪些表演特点？","previous_turns":[]}'
```

使用 `curl -N` 并增加请求头 `Accept: text/event-stream` 可以接收增量内容。`content_delta` 推送正文，`done` 或 `error` 结束请求。客户端断开事件流会取消当前问答。

### 检索实现

1. **识别查询对象**　可选的实体目录用于分析查询和改写别名。默认目录为空，服务直接使用词面与向量检索。
2. **合并候选**　向量检索与词面检索并行。词面得分采用中文双字组合和 IDF 权重，并要求覆盖主体名称。倒数排名融合的向量权重为 1、词面权重为 2，常数为 60。默认语义阈值为 0.78，词面阈值为 0.25，满足其一即可。
3. **选择证据**　按正文去重，优先从每篇文档选取最多两段，候选不足时再补充。多主体问题优先为每个主体保留一条证据。

每个语料版本使用独立集合 `kb-<revision_id>`，按 500 字符切块，相邻片段重叠 50 字符。启动时，服务从 `kb_publications` 读取发布指针，只加载状态为 `ready` 的版本。

**本地嵌入**　服务从显式配置的目录加载 BGE 模型，要求 `config.json`、模型权重与分词器文件齐备，CPU 推理且禁止远程代码。`bge-small-zh` 输出 512 维向量，编码在线程中串行执行。嵌入提供方带 `production_semantic_embedding` 标记，是唯一被接受的语义嵌入实现。

## 图谱查询

`query_heritage_graph` 只接受固定查询模式，不拼接模型生成的 Cypher。全部查询模板均排除 `delisted=true` 节点：

- `projects`、`nearby`　项目列表与在线周边查询。`nearby` 筛选同地区候选，有坐标时计算球面直线距离，缺少坐标时距离为空，返回 `distance_kind="straight_line_km"`，不表示车程。

- `region`、`related`　行政区树下的项目、同类别/同地区/同级别关联。

- `dynasty`、`timeline`、`project_dynasties`　朝代关联与时间线。结果附 `relation_semantics="historical_association"`，朝代关联不能直接当作起源年代。

- `inheritors`、`lineage`　项目传承人与师承路径（限定 1–3 跳）。

- 访问方式为只读驱动（`READ` 访问模式），每次调用独立执行。连接失败按熔断阈值（默认连续 3 次、打开 60 秒）快速失败并返回 `KNOWLEDGE_DEGRADED`。
- 图谱被定位为派生知识资产：同步命令从业务库只读读取项目事实并写入 Neo4j，不回写业务 MySQL。写入带来源属性。文本词面朝代只写 `MENTIONS_DYNASTY`，不写 `ORIGINATED_IN`，起源关系需要经审核的事实来源。

![非遗知识图谱模式图](../assets/diagrams/knowledge/graph.svg)

## 语料维护与发布

维护人员从业务库读取档案，分别构建语料索引和图谱。在线服务仅在启动时读取发布版本。完成发布或下架后，需要重启 Agent 并验证一次检索。

![非遗知识库构建与发布流程图](../assets/diagrams/knowledge/publication.svg)

### 预览目标

从仓库根目录使用 Agent 的 Python 环境。先完成下方的维护配置，再检查源记录数量、清单哈希、当前发布版本、索引计数和图谱变更。

```bash
python -m Agent.scripts.sync_heritage_corpus status
python -m Agent.scripts.sync_heritage_graph
```

### 应用变更

以下命令会写入数据，按需选择其中一项。

```bash
python -m Agent.scripts.sync_heritage_corpus sync --apply
python -m Agent.scripts.sync_heritage_graph --apply
```

- **语料**　清单哈希变化时建立新版本，已有健康版本可以直接发布。当前索引缺失或计数异常时，先撤销发布指针再重建对应集合，检索可能短暂中断。`evaluate` 只读评估质量，`unpublish` 撤销发布。
- **图谱**　默认增量更新，不删除旧关系。`--reconcile-current` 可移除与当前属性冲突的类别、级别和批次关系，并保留人工及历史关系。执行前需成功保存预览日志，写入时还需用 `--confirm-target` 逐字确认 `NEO4J_URI`。

## 依赖与配置

未配置知识能力时，服务仍可启动。部分填写相关配置可能导致启动失败。

- `AGENT_DEV_PUBLISHED_CORPUS_ID`、`AGENT_DEV_KNOWLEDGE_PERSIST_DIR`、`AGENT_DEV_KNOWLEDGE_MODEL_PATH`

  本地开发同时启用语料检索的三项配置，只填写部分配置会报错。三项全缺则不注册检索工具。

- `NEO4J_URI`、`NEO4J_USER`、`NEO4J_PASSWORD`

  图谱读写连接；在线读取可使用只读账号，三项全缺则不注册图谱工具。

- `AGENT_KB_BACKEND`、`AGENT_KB_PERSIST_DIR`、`AGENT_KB_COLLECTION`、`AGENT_KB_EMBEDDING_BACKEND`、`AGENT_KB_EMBEDDING_MODEL_PATH`

  通用知识库配置工厂的键（当前仅支持 `chroma` 与 `local_bge`，嵌入两键需同时提供）；当前开发入口使用上面的 `AGENT_DEV_*` 三项配置加载已发布语料，此组参数用于单独创建检索组件或测试。

- 依赖组 `knowledge`

  `chromadb`、`sentence-transformers` 与 CPU 版 `torch`；不安装时无法运行真实向量索引测试，可运行离线替身测试。

在线服务配置见 [Agent 配置模板](../../.env.example)。真实语料、向量索引与嵌入模型的准备步骤见 [Agent 数据说明](../../data/README.md)。

## 维护命令配置

只在执行数据同步时提供维护凭据。命令优先读取进程环境，其次读取本机 `Agent/.env.maintenance`，最后读取 `Agent/.env`。在线服务不加载维护文件。请勿将写入凭据放入在线服务的环境中。

- 从业务库读取项目时，设置 `AGENT_CORPUS_DB_HOST`、`AGENT_CORPUS_DB_PORT`、`AGENT_CORPUS_DB_NAME`、`AGENT_CORPUS_DB_USER` 和 `AGENT_CORPUS_DB_PASSWORD`。使用仅可查询所需业务表的账号。宿主机连接 Compose 开发库时使用 `127.0.0.1:3307`，库名为 `heritage_db`。
- 写入图谱时，核对 `NEO4J_URI` 指向的目标实例，通过 `NEO4J_USER` 和 `NEO4J_PASSWORD` 提供独立写入账号。

## 基础数据包与恢复

在仓库根目录使用 Agent 的 Python 环境。先运行下列命令查看参数，再用 `validate --pack-dir` 校验数据包。涉及写入的子命令先预览，核对目标后再加 `--apply`。

```bash
python -m Agent.scripts.base_data_pack --help
python -m Agent.scripts.index_provenance --help
```

<details>
<summary>查看隔离环境的恢复顺序和各命令用途</summary>

1. `restore-media` 将缺失的媒体复制到 `--target-media-dir`，不覆盖内容不同的同名文件。
2. `import` 向 `--target-database` 指定的隔离业务库写入项目记录。
3. `rebuild-corpus` 使用独立的 `--kb-database`、`--chroma-dir` 和 `--corpus-id` 构建检索索引并发布。
4. `verify` 核对数据包、业务库和检索索引。提供 `--neo4j-uri` 后还会核对图谱。
5. 如需回滚，使用 `publish` 指定隔离知识库、索引目录、语料编号和此前已就绪的 `--revision-id`。

如需记录模型版本和索引内容，使用 `index_provenance` 指定 `--persist-dir`、`--collection`、`--model-path` 和 `--output`。输出文件应放在索引目录之外。

</details>

数据包工具拒绝将 `heritage_db` 或 `heritage_agent_v1` 作为导入目标，也不能对当前发布目录原地重建。回滚通过切换发布指针完成，原有记录保留。
