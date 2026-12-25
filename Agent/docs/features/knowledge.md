# 知识问答与知识检索

[架构总览](../architecture/overview.md) · [持久化与状态](../architecture/persistence.md) · [智能规划](planning.md) · [Agent 说明](../../README.md)

Agent 的知识能力由两条互补的路径组成：基于已发布语料（Chroma 向量索引与词面检索）的 `search_heritage_knowledge`，以及基于 Neo4j 关系图谱的 `query_heritage_graph`。站点悬浮问答使用前者完成检索与作答；旅行规划中的模型按任务选择两项工具，经研究记录机制保存实际回执。

## 站点问答

前端悬浮助手（[knowledge-assistant.js](../../../frontend/js/components/knowledge-assistant.js)）调用 `POST /api/v1/knowledge/answer`，无需登录，也不创建规划会话。

![悬浮非遗问答面板局部，展示对安塞腰鼓表演形式的回答、引用标记与出处入口](../../../docs/assets/screenshots/knowledge-assistant.jpg)

- **限流与时限**。[knowledge_answer.py](../../orchestration/knowledge_answer.py) 在进程内控制并发与频率（并发达到 2 或 60 秒内 6 次或 1 小时内 30 次即返回 `KNOWLEDGE_RATE_LIMITED`）。单次任务上限 90 秒，与时序链 `Agent 90s < Django 代理 100s < gunicorn 120s < Nginx 300s` 对齐；客户端断开 SSE 会取消仍在进行的任务。
- **检索查询**。仅当问题包含明确指代或缺少主体词时，服务才把上一轮问题拼入检索词；否则只使用当前问题。追问上下文与发给模型的对话历史分别构造，互不替代。
- **证据与回答**。问答服务只选择 `scope=public` 的检索片段（最多 3 条），交给模型生成正文。模型输出必须首行声明状态并经校验：
  - `answered`：有公开证据支持的回答，返回来源编号、标题、摘要与项目标识；
  - `not_found`：资料不足，不附来源；不能据此断言项目或活动不存在；
  - `conversation`：一般对话，不附非遗来源。
- **输出限制**。输入预算 12000 tokens、输出预算 3264 tokens；提示词要求引用编号，回答最长 3200 字符，证据正文单条截断；SSE 模式下以 `content_delta` 增量推送，结束发 `done` 或 `error`。模型状态行非法或超长记为 `invalid_answer`。

```mermaid
flowchart TB
    accTitle: 站点问答与语料检索链路
    accDescr: 前端把问题和最近问答提交到匿名接口，问答服务构造检索词并调用语料检索器。检索器用可选的实体目录改写查询，并行进行向量与词面召回，经融合、去重与主体覆盖判定后返回公开证据。问答服务从中选取最多三条公开片段交给模型，校验回答状态并返回正文与来源。
    q["悬浮助手问题"] --> api["POST /api/v1/knowledge/answer"]
    api --> qa["KnowledgeAnswerService<br/>限流 · 时限 · 查询构造"]
    qa --> retriever["CorpusKnowledgeRetriever<br/>已发布 revision 检索"]
    retriever --> catalog["EntityCatalog（可选注入）<br/>别名改写 · 主体与区域分析"]
    catalog --> recall["并行召回<br/>向量检索 + 词面检索"]
    recall --> fusion["融合与筛选<br/>倒数排名融合 · 去重 · 相关性门槛"]
    fusion --> coverage["主体覆盖与状态<br/>matched / partial / no_match / ambiguous / generic"]
    coverage --> evidence["公开证据片段<br/>scope=public"]
    evidence --> qa
    qa --> model["模型生成<br/>answered / not_found / conversation"]
    model --> result["正文 + 状态 + 最多 3 条来源"]
```

### 检索实现

- **实体目录**。[entity_catalog.py](../../knowledge/retrieval/entity_catalog.py) 只做查询分析与别名改写，不做检索、不做 IO。默认构造为空目录，此时检索走通用词面与向量语义；当前开发装配未注入实体条目，测试或未来的调用方可显式注入目录条目。不注入时不会读取任何私有文件。
- **双路召回与融合**。[corpus_retrieval.py](../../knowledge/retrieval/corpus_retrieval.py) 并行执行向量召回与词面召回。词面打分在 [lexical.py](../../knowledge/retrieval/lexical.py) 中基于中文 bigram 与 IDF 权重，并要求主体名覆盖；融合采用倒数排名融合（向量权重 1、词面权重 2，常数 60），合格线默认 `min_semantic_score=0.78` 或 `min_lexical_score=0.25`；按正文去重、每个文档最多 2 条主选；多主体查询保证每个主体先保留一条证据。
- **状态语义**。检索结果状态为 `matched`、`partial`、`no_match`、`ambiguous`、`generic` 之一；状态由实际证据反推，不出现 `matched` 与空证据并存。`scope` 默认只认 `public`，未标注 scope 的语料不可见。
- **发布版本隔离**。每个语料 revision 对应独立集合 `kb-<revision_id>`（[ingest.py](../../knowledge/ingestion/ingest.py)），切块参数为 500 字符窗口、50 字符重叠。已发布指针保存在 `kb_publications`；读取使用装配时按指针绑定的、状态为 `ready` 的 revision。发布与下架对**下一次装配**（重启 Agent 进程或重建组合）生效，已启动进程继续持有上次装配的 revision，需重启确认。旧系统目录 `Agent/data/legacy/chromadb` 被 [chroma_index.py](../../knowledge/indexes/chroma_index.py) 显式拒绝，避免误读。
- **本地嵌入**。[bge_embedding.py](../../knowledge/indexes/bge_embedding.py) 从显式配置的目录加载 BGE 模型，要求 `config.json`、模型权重与分词器文件齐备，CPU 推理且禁止远程代码；`bge-small-zh` 输出 512 维向量，编码在线程中串行执行。嵌入提供方带 `production_semantic_embedding` 标记，是唯一被接受的语义嵌入实现。

## 图谱查询

`query_heritage_graph`（[knowledge_tools.py](../../tools/knowledge_tools.py)）只接受固定查询模式，不拼接模型生成的 Cypher；模板定义在 [neo4j_reader.py](../../infrastructure/knowledge_graph/neo4j_reader.py)，全部排除 `delisted=true` 节点：

| 模式 | 内容 |
| --- | --- |
| `projects`、`nearby` | 项目列表与周边项目；`nearby` 以同地区候选计算球面直线距离，返回 `distance_kind="straight_line_km"`，不表示车程 |
| `region`、`related` | 行政区树下的项目、同类别/同地区/同级别关联 |
| `dynasty`、`timeline`、`project_dynasties` | 朝代关联与时间线；结果附 `relation_semantics="historical_association"`，朝代关联不能直接当作起源年代 |
| `inheritors`、`lineage` | 项目传承人与师承路径（限定 1–3 跳） |

- 访问方式为只读驱动（`READ` 访问模式），每次调用独立执行；连接失败按熔断阈值（默认连续 3 次、打开 60 秒）快速失败并返回 `KNOWLEDGE_DEGRADED`。
- 图谱被定位为派生知识资产：同步命令从业务库只读读取项目事实并写入 Neo4j，不回写业务 MySQL。写入带来源属性；文本词面朝代只写 `MENTIONS_DYNASTY`，不写 `ORIGINATED_IN`，起源关系需要经审核的事实来源。

## 语料维护与发布

维护命令位于 `Agent/scripts/`，默认 dry-run，显式 `--apply` 才写入；执行前先核对目标数据库与索引目录。详细命令与权限说明见 [Agent README 的人工维护一节](../../README.md#知识查询与人工维护)。

```mermaid
flowchart TB
    accTitle: 语料与图谱的人工维护和发布
    accDescr: 维护人员从业务库只读读取项目资料，经切块和嵌入校验形成不可变语料 revision 并写入独立 Chroma 集合；健康检查通过后切换发布指针，供在线检索读取。图谱同步独立读取业务库并写入 Neo4j。服务运行和对话过程不触发任何导入或发布。
    biz[("Django 业务库<br/>heritage_db（只读）")] -->|sync_heritage_corpus| ingest["语料构建<br/>清单哈希 · 500/50 切块"]
    ingest --> rev["不可变 revision<br/>draft → validated → indexing → ready"]
    rev --> chroma[("Chroma · kb-revision 集合")]
    chroma --> publish["健康检查与发布<br/>kb_publications 指针"]
    publish --> online["在线检索<br/>装配时绑定已发布 revision"]
    biz -->|sync_heritage_graph| graphsync["图谱增量同步<br/>MERGE/SET + 来源属性"]
    graphsync --> neo4j[("Neo4j")]
    neo4j --> onlineGraph["图谱只读查询"]
```

- **语料同步**：`python -m Agent.scripts.sync_heritage_corpus status` 只读体检（源行数、清单哈希、发布指针、revision 与索引计数）；`sync --apply` 根据清单哈希决定：新哈希导入新 revision；已有健康 revision 则发布；当前发布 revision 的索引缺失或计数不符时，先下架发布指针、重建该 revision 的 Chroma 集合，再重新发布（期间在线检索可能短暂不可用，且需重启 Agent 使变更生效）。`evaluate` 在不写入的前提下检查检索健康与质量；`unpublish` 下架发布指针（下一次装配生效）。
- **数据库与索引重建**：`base_data_pack` 支持数据包校验、隔离导入、重建语料、逐项核对与切回旧 revision（回滚只切指针，不删行）。命令拒绝把 `heritage_db` 或 `heritage_agent_v1` 当作导入目标，也拒绝把当前发布索引目录当作重建目标。
- **溯源**：`index_provenance` 只读记录模型文件哈希、向量维度、切块参数与集合内容哈希，输出到索引目录之外。
- **图谱同步**：`sync_heritage_graph` 默认预览；`--apply` 执行增量写入；`--reconcile-current --apply` 清理与当前属性矛盾的类别/级别/批次关系并保留人工与历史关系；清理类选项需逐字确认目标 `NEO4J_URI` 并先落盘预览日志。

## 依赖与配置

知识能力是可选装配项，不配置时服务仍可启动并提供其余功能：

| 配置 | 说明 |
| --- | --- |
| `AGENT_DEV_PUBLISHED_CORPUS_ID`、`AGENT_DEV_KNOWLEDGE_PERSIST_DIR`、`AGENT_DEV_KNOWLEDGE_MODEL_PATH` | 本地开发同时启用语料检索的三项配置，缺一为半配置并报错；三项全缺则不注册检索工具 |
| `NEO4J_URI`、`NEO4J_USER`、`NEO4J_PASSWORD` | 图谱读写连接；在线读取可使用只读账号，三项全缺则不注册图谱工具 |
| `AGENT_KB_BACKEND`、`AGENT_KB_PERSIST_DIR`、`AGENT_KB_COLLECTION`、`AGENT_KB_EMBEDDING_BACKEND`、`AGENT_KB_EMBEDDING_MODEL_PATH` | 通用知识库配置工厂的键（当前仅支持 `chroma` 与 `local_bge`，嵌入两键需同时提供）；当前开发入口使用上面的 `AGENT_DEV_*` 三键装配已发布语料，该组键供工厂/测试等显式装配使用 |
| 依赖组 `knowledge` | `chromadb`、`sentence-transformers` 与 CPU 版 `torch`；不安装时无法运行真实向量索引测试，可运行离线替身测试 |

模型、维护脚本的完整环境变量见 [Agent 配置模板](../../.env.example) 与 [.env.maintenance.example](../../.env.maintenance.example)。真实语料、向量索引与嵌入模型需按 [Agent 数据说明](../../data/README.md) 自行准备与维护。

## 相关源码

- 检索与索引：[corpus_retrieval.py](../../knowledge/retrieval/corpus_retrieval.py)、[entity_catalog.py](../../knowledge/retrieval/entity_catalog.py)、[lexical.py](../../knowledge/retrieval/lexical.py)、[chroma_index.py](../../knowledge/indexes/chroma_index.py)、[bge_embedding.py](../../knowledge/indexes/bge_embedding.py)
- 语料与发布：[ingestion.py](../../knowledge/ingestion/ingestion.py)、[ingest.py](../../knowledge/ingestion/ingest.py)、[heritage_source.py](../../knowledge/ingestion/heritage_source.py)、[base_data_pack.py](../../knowledge/ingestion/base_data_pack.py)
- 图谱：[neo4j_reader.py](../../infrastructure/knowledge_graph/neo4j_reader.py)、[sync_service.py](../../infrastructure/knowledge_graph/sync_service.py)、[mysql_sync_source.py](../../infrastructure/knowledge_graph/mysql_sync_source.py)
- 工具与维护：[knowledge_tools.py](../../tools/knowledge_tools.py)、[sync_heritage_corpus.py](../../scripts/sync_heritage_corpus.py)、[sync_heritage_graph.py](../../scripts/sync_heritage_graph.py)、[index_provenance.py](../../scripts/index_provenance.py)
