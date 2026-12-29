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
| `answered` | 公开资料支持回答 | 编号、标题、摘要和项目或政策、资讯的站内详情入口 |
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

1. **识别查询对象**　正式装配读取同版目录中的项目名、别名、类别、地区和各级认定，结合词面与向量检索。项目、章节、名录、机构、关联人物、政策与资讯分别建立证据，只有项目相关资料携带项目标识。
2. **合并候选**　向量检索与词面检索并行。词面得分采用中文双字组合和 IDF 权重，并要求覆盖主体名称。倒数排名融合的向量权重为 1、词面权重为 2，常数为 60。默认语义阈值为 0.78，词面阈值为 0.25，满足其一即可。
3. **选择证据**　按正文去重，优先从每篇文档选取最多两段，候选不足时再补充。多主体问题优先为每个主体保留一条证据，按最终返回的片段判断覆盖范围。多个项目共用别名时提示澄清。

每个语料版本使用独立集合 `kb-<revision_id>`，按 500 字符切块，相邻片段重叠 50 字符。启动时，服务从 `kb_publications` 读取发布指针，只加载状态为 `ready` 的版本。

**本地嵌入**　服务从显式配置的目录加载 BGE 模型，要求 `config.json`、模型权重与分词器文件齐备，CPU 推理且禁止远程代码。`bge-small-zh` 输出 512 维向量，编码在线程中串行执行。嵌入提供方带 `production_semantic_embedding` 标记，是唯一被接受的语义嵌入实现。

## 图谱查询

图谱只接受 `query_heritage_graph` 的固定查询模式。在线连接使用只读访问，读取记录前后均核对目录摘要与图谱发布记录。连接失败按熔断阈值（默认连续 3 次、打开 60 秒）快速失败，返回 `KNOWLEDGE_DEGRADED`。

- `projects`、`nearby` 按名称、别名、类别、地区或编号查项目。目录图不提供导航坐标，也不为文化流布点计算距离。
- `region`、`related` 查询流布地区或同类别、同地区、共同认定级别的项目。最高级别用于展示，级别交集由多条认定决定。
- `recognitions` 保留各地名录记录。只有 `protection_pairs` 明示的对应关系可将申报地与保护单位配对。
- `people` 列出全部关联人物。`inheritors` 只列有个人认定的传承人，携带个人批次、编号及相应项目认定键。`organizations` 分别说明机构职责。
- `places` 返回地点性质、地址与可访状态。历史展演地点、机构地址、文化分布区域均不能据此生成导航链接。
- 朝代、时间线与师承查询保留只读入口。没有明确关系时返回空结果，正文提及或同名不构成关系证据。

## 语料维护与发布

Django 从 MySQL 导出已发布业务内容，语料和图谱分别从同一份 UTF-8 快照构建。管理后台修改使原快照失效。目录缺失、摘要不符或语料版本失效时停止使用旧资料。重新导出后发布两项派生数据，再重启 Agent 并验证检索。关闭的知识能力可以跳过。

构建期间如有编辑，发布前复核快照失败会阻止语料指针切换或回滚图谱事务。请重新导出后再同步。在线检索会核对语料发布记录和每条返回证据的目录摘要。即使重建后重新发布同一版本，也要重启 Agent，使其重新打开索引集合。

### 预览目标

从仓库根目录运行。先完成下方的维护配置，用后端环境执行导出命令，再用 Agent 环境检查源记录数量、清单哈希、当前发布版本、索引计数和图谱变更。

```bash
python backend/manage.py export_catalog
python -m Agent.scripts.sync_heritage_corpus status
python -m Agent.scripts.sync_heritage_graph
```

### 应用变更

以下命令会写入数据，请对所有已启用的知识能力分别执行。

```bash
python -m Agent.scripts.sync_heritage_corpus sync --apply
python -m Agent.scripts.sync_heritage_graph --apply --confirm-target "$NEO4J_URI"
```

- **语料**　清单哈希变化时建立新版本，已有健康版本可以直接发布。当前索引缺失或计数异常时，先撤销发布指针再重建对应集合，检索可能短暂中断。`evaluate` 只读评估质量，`unpublish` 撤销发布。
- **图谱**　请核对目标为独立空库或本命令管理的目录图谱。写入时必须通过 `--confirm-target` 明确指定与 `NEO4J_URI` 一致的地址（PowerShell 用 `$env:NEO4J_URI`）。指纹相同默认跳过，投影逻辑调整时可加 `--force`。命令先保存预览，拒绝覆盖其他节点和人工关系，目录节点、关系和发布摘要在同一事务内替换。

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

- Django 与 Agent 都要设置 `AGENT_CATALOG_SNAPSHOT`，指向同一份快照。使用绝对路径，容器应共享目录并授予 Django 写入、Agent 只读权限。不要仅挂载单个文件，导出使用原子替换，后台失效操作需要让所有读者立即可见。线上 Agent 无需业务库账号。
- 写入图谱时，核对 `NEO4J_URI` 指向的目标实例，通过 `NEO4J_USER` 和 `NEO4J_PASSWORD` 提供独立写入账号。

## 恢复后的知识服务

恢复业务库后，重新导出已发布内容，并使用同一份快照更新已启用的知识服务。重启 Agent 后核对检索结果与引用。项目、名录和地点关系见[业务目录与数据关系](../../../docs/data-design.md)。
