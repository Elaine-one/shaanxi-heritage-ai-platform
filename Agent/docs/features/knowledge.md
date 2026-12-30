# 非遗知识检索与发布

[站点问答](#站点问答) · [混合检索](#检索实现) · [图谱查询](#图谱查询) · [维护配置](#维护命令配置) · [首次发布与更新](#语料维护与发布) · [恢复与排查](#恢复后的知识服务)

「凤翔泥塑的虎头挂片是怎么做出来的」需要可引用的文字资料。「同地区还有哪些项目」需要项目之间的关系。站点问答直接检索公开语料，规划助手则可以按需要选择语料检索或图谱查询。两者都无法仅凭项目档案确认某一天的场次和余票。

## 站点问答

<p align="center">
  <img src="../../../docs/assets/screenshots/knowledge-assistant.jpg" alt="非遗小助手分步介绍虎头挂片的和泥、制坯和彩绘工序，并列出凤翔泥塑项目卡片和两条出处入口" width="420">
</p>

图中项目卡片的照片及许可见[截图与图片来源](../../../docs/features.md#截图与图片来源)。

`POST /api/v1/knowledge/answer` 接受最长 500 字符的问题和最近三轮问答，无需登录。只有追问包含指代或缺少主体时，服务才会把最近的用户问题按轮次补入检索词。检索优先使用本轮明确的对象，连续指代按由近到远的顺序查找，历史答复不能充当证据。识别到开头独立的换题表达时，检索和生成从该轮重新接续，旧话题中的编号和日期也不再视为用户正在纠正的原值。

![非遗知识检索与问答流程图](../assets/diagrams/knowledge/answer.svg)

服务最多选取 5 条 `scope=public` 的证据，单条正文最多 1,600 字符，合计不超过 4,800 字符。模型先声明回答状态。资料只支持部分问题时，先回答能确认的部分，另行区分一般背景。用户要求仅依据平台或指定原文时，模型应遵守来源限制。没有命中只说明本次未取到资料。

多个项目共用同一别名时，用户可以询问各自的特点。只有全部候选项目都有公开资料，才允许按项目分别作答。此时流式接口等到终稿引用覆盖各项目后再发送正文。用户需要确定唯一对象而线索不足时，助手应先澄清。项目来源覆盖检查无法判定每句解释是否与所引资料相符。

服务将形如 `[１,２]` 的数字列表展开为 `[1][2]`，再逐项检查可见性和本轮出处。只有实际引用的来源随回答返回，编号保留证据原序号。除日常交流外，还检查新出现的名录号、个人编号和完整日期是否见于所引资料，并按同一行的相邻引用排查错引。用户问题中的值可能是需要纠正的前提，程序不据此判定答案正确或错误。主体归属、肯定或否定以及因果关系仍需核对原文。

| 状态 | 页面含义 | 来源 |
| --- | --- | --- |
| `answered` | 公开资料支持回答 | 编号、标题、摘要和项目或政策、资讯的站内详情入口 |
| `general` | 一般文化说明，可继续追问，未用平台资料核实 | 无 |
| `not_found` | 资料不足或主体需要澄清，项目或活动仍可能存在 | 可引用用于解释或澄清的背景资料 |
| `conversation` | 普通对话 | 无 |

**请求限制**　单进程同时处理 2 个请求，60 秒内最多接受 6 次，一小时内最多 30 次。触发限流时错误码为 `KNOWLEDGE_RATE_LIMITED`。普通请求返回 HTTP 429，已经打开的事件流通过 `error` 事件通知客户端。任务时限取模型请求超时与 90 秒中的较小值。Nginx 代理读取超时 300 秒，独立开发的 Django 非流式代理读取超时 100 秒。

**生成预算**　输入预算 12,000 tokens，内容输出预算 3,264 tokens，正文最长 3,200 字符。调用模型时还要考虑推理预留。检索和模型故障按错误处理，与资料不足分开。

### 本地请求示例

启用语料检索和模型后，直接向独立运行的 Agent 发送请求。使用 Compose 开发环境时将宿主机端口换成 `8011`。此操作可能产生模型费用。

```bash
curl -s http://127.0.0.1:8010/api/v1/knowledge/answer \
  -H 'Content-Type: application/json' \
  -d '{"question":"安塞腰鼓有哪些表演特点？","previous_turns":[]}'
```

使用 `curl -N` 并增加请求头 `Accept: text/event-stream` 可以接收增量内容。`content_delta` 推送正文预览。客户端以 `done` 的正文和来源为准，收到 `error` 时撤回预览。这次问答不创建规划会话，断开事件流会取消请求。

### 检索实现

1. **识别查询对象**　先在同版公开目录中定位正式名、规范名、别名、名录项目名、人物、机构与文章标题，再分析问题中的描述。跨项目的同名人物按关系文档区分，整批名录的标题不能用来认定单个项目。
2. **合并候选**　语义向量与中文双字词面并行召回，默认门槛分别为 0.78 和 0.25。按发布集合与可见范围复用分词结果。明确的业务标识可直接在同版可见分块中查找，弱名称线索不能触发这种补查。描述性问题允许语义结果由正文线索印证，避免仅命中地区或认定字段。
3. **选择证据**　两路候选按等权倒数排名融合，常数为 60，结合语义得分、正文对属性词的覆盖和文档类型排序。先给项目和明确的关系文档分配位置，再按相关度补齐。多个项目的候选会优先补充已有片段尚未覆盖的问题线索。报道可以补充资料，但不能替代项目身份。
4. **定位政策原文**　可用正式标题、目录派生的简称或公文头中的文号查找文件。指定条号时优先保留条首及可能的后续片段。条首命中不保证整条已返回。并列文件请逐份核对条号和原文。
5. **理解反馈**　`matched` 描述命中的主体。个人编号按完整编号反查项目下的人物记录。无词面结果时，同一项目的两篇文档在向量前两位且首段有正文印证，可作为未确认的线索。地区、项目和条号同时匹配的政策候选仍需核对文件全称和文种。`partial` 可表示依据有限或文件待确认，`missing_subjects` 列出本次未提供的对象。`ambiguous` 提示存在歧义。规划助手的 `search_heritage_knowledge` 默认返回 5 段，可在 1 至 8 段内指定。

项目简介、章节、认定记录、相关机构和人物按来源分别组织成文档，资讯和政策按文章保留。每个语料版本使用独立的 Chroma 集合 `kb-<revision_id>`，按 500 字符切块，相邻片段重叠 50 字符。启动时，服务从 `kb_publications` 读取发布指针，只加载状态为 `ready` 且清单与当前快照一致的版本。

**本地嵌入**　建索引与查询使用同一版本的本地 BGE 模型。`bge-small-zh` 输出 512 维向量，编码在线程中使用 CPU 串行执行。服务启动时检查[模型目录](../../data/README.md#本地路径)并试编码，不会自动下载权重。

## 图谱查询

规划助手通过 `query_heritage_graph` 的固定查询模式读取 Neo4j。图谱以项目的 `public_id` 标识项目节点，区分名录认定、人物、机构、地区、场所和关联资讯。政策原文通过语料检索查找。在线查询使用只读会话，读取前后核对目录摘要与图谱发布记录。连续读取失败会触发熔断，默认连续 3 次后暂停尝试 60 秒，返回 `KNOWLEDGE_DEGRADED`。

工具参数 `heritage_id` 采用 `heritage-<项目数字主键>` 格式。只知道人名或机构名时，先用 `projects` 反查项目，再用返回的 `heritage_id` 查询 `people`、`inheritors`、`organizations`、`recognitions` 或 `places`。

- `projects` 可按编号、项目名、别名、认定名、类别、地区、人物、机构、地点和名录条件查找。`nearby` 提供地区关联，目录图不提供导航坐标或地理距离。
- `region` 和 `projects` 的 `region_scope` 可区分 `display` 展示地区、`distribution` 流布地、`applicant` 申报地、`related` 相关地区和 `place` 场所。默认 `any` 汇总前四种。地区角色命中不能证明名录原文采用现地名，核对申报原文时使用 `region_scope=applicant` 并查阅具体认定。多个地区用顿号分隔，`region_match` 默认 `all`。`related` 可查询同类别、同地区或共同认定级别的项目。
- `recognitions` 保留各地名录记录。级别、年份、批次和保护单位筛选须由同一条认定满足。只有 `protection_pairs` 明示的对应关系可将申报地与保护单位配对。
- `people` 和 `organizations` 支持按姓名或机构名称、原始角色筛选。`inheritors` 只列有个人认定的传承人，携带个人批次、编号及相应项目认定键。
- `places` 返回地点性质、地址与可访状态。历史展演地点、机构地址、文化分布区域均不能据此生成导航链接。
- 朝代、时间线与师承查询保留只读入口。没有明确关系时返回空结果，正文提及或同名不构成关系证据。

工具默认每页 10 条，仅 `people` 和 `organizations` 默认每页 20 条。根据 `has_more` 与 `next_offset` 使用原筛选条件继续分页，勿将首页当成完整集合。有来源时，`references` 列出本页出处。`nearby` 不返回此字段。没有匹配、页码超出范围、未收录关系与资料不足各有独立状态。参数错误、发布版本失配或读取失败按错误契约返回。

## 依赖与配置

空站可以先启动业务服务。只安装依赖或创建空索引目录无法提供问答。首次发布前准备一份已获授权、至少含一个已发布项目的[业务目录](../../../docs/data-design.md#目录导入与恢复)。

| 能力 | [Agent 配置](../../.env.example) | 启用条件 |
| --- | --- | --- |
| 站点问答、规划语料检索 | `AGENT_DEV_PUBLISHED_CORPUS_ID`、`AGENT_DEV_KNOWLEDGE_PERSIST_DIR`、`AGENT_DEV_KNOWLEDGE_MODEL_PATH` | 安装 `knowledge` 依赖，准备本地模型和可写索引目录。在线启动还要求有可用的发布版本 |
| 规划图谱查询 | `NEO4J_URI`、`NEO4J_USER`、`NEO4J_PASSWORD` | 使用独立的 Neo4j 实例。Compose 默认注入连接配置，查询时才检查图谱是否已发布 |
| 两者共用 | `AGENT_CATALOG_SNAPSHOT` | 指向同一份公开目录快照，Django 可写，Agent 只读 |

独立运行时，每组连接或检索配置都要整组填写。整组留空可关闭对应能力，部分填写会导致启动失败。未启用语料检索时，站点问答返回 `KNOWLEDGE_DEGRADED`。`AGENT_KB_*` 供单独构造检索组件和测试使用，在线入口读取上表所列配置。

### 维护命令配置

- **快照路径**　在 Django 和 Agent 两端设置绝对路径。Compose 将宿主机 `data/snapshot/` 挂载到两个容器的 `/catalog/`，文件为 `published.json`。导出会原子替换文件，失效时会删除文件，必须共享整个目录。
- **数据库**　语料命令通过 `AGENT_DB_*` 连接 `heritage_agent_v1`，从快照读取业务内容。Agent 无需直接查询 Django 业务表。图谱发布需要创建约束和写入图数据的权限。
- **凭据**　Agent 维护命令依次读取进程环境、`Agent/.env.maintenance`、`Agent/.env`，同名配置以前者为准。在线服务不加载维护文件。Compose 默认把 Neo4j 初始化账号也传给 Agent，在线代码的只读查询方式不能限制账号权限。部署时如需隔离权限，应分别为在线服务和一次性维护容器提供只读与写入账号，并核对容器实际收到的环境变量。

## 语料维护与发布

Django 导出公开项目、政策与资讯，语料和图谱各自从同一份 UTF-8 快照构建。后台发布、修改公开内容或撤回时，Django 删除已配置的快照，后续知识查询暂停使用旧资料。仅编辑未发布草稿或调整首页推荐顺序不会删除快照。

![非遗知识库构建与发布流程图](../assets/diagrams/knowledge/publication.svg)

选择[独立运行](#独立运行)或 [Docker Compose](#docker-compose)，从仓库根目录使用 Bash 分步执行。未启用的能力可跳过相应的预览和写入。已有环境应先[备份](../../../docker/README.md#整站备份与恢复)，暂停目录编辑，等规划任务结束后停止 Agent。任何一步失败先排查，避免两项服务使用不同版本。

**先区分导出、预览和发布。** `export_catalog` 会写入快照并输出内容摘要 `digest`。语料 `status` 和不带 `--apply` 的 `sync` 不切换发布版本，但连接 Agent 库时可能执行待应用的迁移。图谱预览只统计快照能生成的节点和关系，不连接目标实例。两类维护命令都会尝试写运维日志。

### 独立运行

按 [Django](../../../backend/README.md#本地开发) 和 [Agent](../../README.md#本地开发) 的说明准备环境，完成业务迁移与目录导入。启用语料时，安装依赖的命令为 `uv sync --project Agent --locked --group dev --extra knowledge`。将[本地路径](../../data/README.md#本地路径)填入相应配置文件。下列示例使用本机专用 Neo4j，按实际目标替换地址。

```bash
uv run --project backend --no-sync python backend/manage.py export_catalog
uv run --project Agent --no-sync python -m Agent.scripts.sync_heritage_corpus status
uv run --project Agent --no-sync python -m Agent.scripts.sync_heritage_graph
```

核对[预览结果](#核对发布结果)和目标实例后，对已启用的能力分别执行写入。图谱命令的确认地址必须与实际 `NEO4J_URI` 一致。

```bash
uv run --project Agent --no-sync python -m Agent.scripts.sync_heritage_corpus sync --apply
uv run --project Agent --no-sync python -m Agent.scripts.sync_heritage_corpus status
uv run --project Agent --no-sync python -m Agent.scripts.sync_heritage_graph \
  --apply --confirm-target bolt://127.0.0.1:7687
```

核对成功后，启动 Django 和 Agent。在线服务与维护命令应指向同一套数据库、模型、索引和快照。

### Docker Compose

先按[整站说明](../../../docker/README.md#数据目录与初始化)准备配置、证书、镜像和独立的数据目录。启用语料时确认 Agent 镜像已安装检索依赖，且 `Agent/.env` 已填好语料三项配置。以下示例使用开发配置，部署时将 `compose.dev.yaml` 换成 `compose.deploy.yaml`。在同一个 Bash 会话中执行。

```bash
dc() {
  docker compose --project-directory . \
    -f docker/compose.yaml -f docker/compose.dev.yaml "$@"
}
dc config --quiet
```

**只在首次初始化空库时执行以下三条命令。** 一次性容器使用 `--no-deps`，以便在尚未发布语料时单独迁移业务库。已有业务目录的环境跳过此步骤。

```bash
dc up -d --wait mysql redis neo4j minio
dc run --rm --no-deps init-permissions
dc run --rm --no-deps backend python manage.py migrate --noinput
```

新库先[导入或恢复目录](../../../docs/data-design.md#在-compose-中执行)。再次发布前，确认依赖服务可用、暂停编辑并用 `dc stop agent` 停止在线 Agent。导出快照并检查两项预览。

```bash
dc run --rm --no-deps backend python manage.py export_catalog
dc run --rm --no-deps agent python -m Agent.scripts.sync_heritage_corpus status
dc run --rm --no-deps agent python -m Agent.scripts.sync_heritage_graph
```

按下表[核对预览](#核对发布结果)，再分别发布。先确认 Neo4j 已接受连接，容器运行状态无法保证数据库已经就绪。示例使用 Compose 内部地址。

```bash
dc run --rm --no-deps agent python -m Agent.scripts.sync_heritage_corpus sync --apply
dc run --rm --no-deps agent python -m Agent.scripts.sync_heritage_corpus status
dc run --rm --no-deps agent python -m Agent.scripts.sync_heritage_graph \
  --apply --confirm-target bolt://neo4j:7687
```

核对完成后用 `dc up -d` 启动整站，运行 `dc ps` 检查服务状态。更改过环境变量时也用 `up -d` 应用配置。

### 核对发布结果

| 检查项 | 发布前 | 发布后 |
| --- | --- | --- |
| 语料 | 查看 `source` 的记录、文档和分块数及 `manifest_hash`。若 `action=blocked`，先检查未就绪的版本 | `status` 应显示 `action=noop`，`published_revision_id` 与 `matched_revision.revision_id` 一致，实际分块数与预期相同 |
| 图谱 | 核对 `digest` 与导出值一致，检查节点与关系数，确认目标是专用空库或本命令管理的目录图谱 | 核对摘要与命令退出状态。相同摘要默认跳过替换，`applied=false` 也可能表示无需更新 |

- **语料版本**　清单变化时创建新版本，已有健康集合可复用。修复已发布的异常集合前会先撤销指针。单独下架用 `unpublish --apply`，保留版本记录和索引。`evaluate` 默认核对元数据和索引计数，增加 `--sample-query` 可做冒烟检索，回答质量需要另行验证。
- **图谱替换**　正式写入前保存预览，发现非目录节点或非托管关系时拒绝替换。目录节点、关系和发布摘要在同一事务内更新。只有投影规则变化而快照摘要未变等情况才需要 `--force`。
- **版本一致性**　两项发布独立提交。构建期间若快照变化，发布前复核失败会阻止语料指针切换或回滚图谱事务。重新导出后逐项检查，已经成功的一项不会随另一项回滚。

## 恢复后的知识服务

[恢复业务目录](../../../docs/data-design.md#目录导入与恢复)后，重新导出快照并按上面的流程发布。单独复制 Chroma 目录无法恢复 MySQL 的发布记录。即使重建后发布同一版本，也要重新启动 Agent，确保它重新打开索引。图谱在后续查询时读取发布摘要。

| 现象 | 排查顺序 |
| --- | --- |
| Agent 启动失败 | 检查语料三项配置、模型文件、目录快照、`ready` 版本和对应索引集合。确认维护命令与服务使用相同的挂载目录 |
| 页面资料已更新，问答暂不可用 | 核对快照是否存在、内容摘要是否匹配，检查语料发布指针与已加载版本。在线检索前后会核对目录和指针，返回证据的摘要也必须一致 |
| 问答有出处，图谱查不到 | 先区分图谱读取错误与零命中。检查图谱发布摘要、项目编号、地区角色、分页与原始关系 |
| 回答和页面资料不一致 | 发起新问题，核对引用对应的项目、文种、日期和原文。旧回答和历史攻略不会自动重写 |

最后用已发布的项目验证详情和问答出处，再在规划工作台核对一项已知的名录关系。健康检查通过只说明相应探针就绪。
