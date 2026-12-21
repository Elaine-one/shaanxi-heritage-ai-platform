# 陕西非遗 Agent

Agent 为非遗问答、旅行规划和 HTML 攻略提供对话服务。运行入口是 `Agent.bootstrap.dev_server`，HTTP/SSE 位于 `api_v1`，模型工具位于 `tools`。文档见 [v1.0 文档导航](docs/v1.0/README.md)。

> 本模块用于个人技术作品展示，欢迎浏览学习。除法律、平台条款及既有有效许可允许的情形外，部署、使用、修改或分发须事先取得权利人书面许可。第三方内容适用各自条款。详见[根目录权利声明](../LICENSE)。

## 启动

主运行方式是仓库根目录的 Docker Compose（见[根目录说明](../README.md)）。本地直接运行 Agent 仅用于开发调试，依赖用 [uv](https://docs.astral.sh/uv/) 管理（`pyproject.toml` + `uv.lock`），按 [.env.example](.env.example) 配置 `Agent/.env`：

```bash
# 从仓库根执行（Agent 包位于仓库根下，不能在 Agent/ 目录直接 -m Agent...）
uv sync --project Agent --extra knowledge   # 知识检索依赖（本地 BGE 嵌入 + Chroma）
Agent/.venv/bin/python -m Agent.bootstrap.dev_server
```

启动前准备：

- Django 网站与身份服务默认运行在 `127.0.0.1:8000`，按[根目录说明](../README.md)配置。
- `AGENT_DB_*` 默认 `localhost:3306` + `heritage_agent_v1`，只需提供用户名与密码。
- `LLM_*` 配置对话模型；地图、知识与图谱能力按配置启用。
- 使用 RAG 时在本地准备已发布 collection 和 BGE 模型（数据资产不随仓库分发，见 [data/README.md](data/README.md)），然后取消 `Agent/.env` 中知识三键的注释；不配置时知识能力不装配、服务仍可启动。使用图谱时准备只读 Neo4j 连接。

默认监听 8010：[API 文档](http://127.0.0.1:8010/api/v1/docs)、[live](http://127.0.0.1:8010/api/v1/health/live)、[ready](http://127.0.0.1:8010/api/v1/health/ready)。网站登录后进入[工作台](http://127.0.0.1:8000/pages/agent-workbench.html)。健康探针表示服务装配状态，供应方实际调用需单独验证。

## 配置与模型

进程环境优先于 `Agent/.env`，不进行变量插值。切换模型时修改同一组 `LLM_PROVIDER`、`LLM_BASE_URL`、`LLM_MODEL` 与密钥，再重启 Agent。旧配置可放在注释块中，同一键只留一个有效值。厂商默认地址见[模型默认值](core/llm_defaults.py)。

| 配置 | 作用 |
| --- | --- |
| `LLM_ENABLE_THINKING` | 留空用通道默认，0/1 控制支持该参数的模型是否计算思考 |
| `AGENT_STREAM_THINKING` | 控制思考通道是否向前端投影，与模型计算开关独立 |
| `AGENT_DEV_PUBLISHED_CORPUS_ID`、`AGENT_DEV_KNOWLEDGE_PERSIST_DIR`、`AGENT_DEV_KNOWLEDGE_MODEL_PATH` | 显式选择语料、索引目录及嵌入模型；三项同时提供 |
| `NEO4J_*` | 在线图谱读取；在数据库支持权限划分时使用只读账号 |
| `AGENT_DEV_TRAVEL_PROVIDER_FACTORY` | 装配规划及地图、路线、天气能力 |
| `MINIO_*` | 可选：报告 HTML 静默归档到对象存储（按用户/日期/计划分层，审计用；读取仍走 MySQL） |

完整配置以模板和读取器为准。密钥、本地配置、日志与真实对话不提交。

## 对话执行与规划交付

1. [HTTP 入口](api_v1/routes.py)校验登录和会话归属，为消息创建 Run。工作台通过 SSE 查看进度，通过 Transcript 恢复正文。
2. [执行内核](runtime/loop/agent_kernel/steps.py)控制调用预算、工具调度、提问暂停和终止。[模型适配器](runtime/model_provider.py)处理供应方协议及用量，[上下文投影](context/step_context.py)为每次调用选取所需历史和研究引用。
3. 规划工具保存带版本的工作稿。攻略以工作稿和出行条件版本为输入，发布后形成独立的 HTML 成果。对话、规划快照和下载入口读取对应的服务端结果。

交付状态、版本冲突和恢复行为见[攻略协作与交付契约](docs/v1.0/05-正式规格/攻略协作与交付契约.md)。

## 知识查询与人工维护

浏览首页、名录、项目详情、地图、资讯、政策和论坛时，点击右下角的悬浮角色即可提问。找到相关资料后，可在回答下展开出处。旅行规划从个人中心进入工作台，需要登录。

在线工具和规划消费者读取人工维护的知识资产：

- `search_heritage_knowledge`：已发布语料的词面/向量召回、融合、去重及相关性筛选，返回可定位原文。
- `query_heritage_graph`：固定参数化模板，读取项目详情、邻近、地域、类别/级别关联、传承人与师承路径。直线距离不代表车程；历史朝代关联不能直接证明起源年代。
- 规划与报告复用图谱项目接口，不回源业务 MySQL。模型按任务选择能力，Harness 管理权限、预算、执行与证据记录。

复制 [.env.maintenance.example](.env.maintenance.example)为 `Agent/.env.maintenance`，配置业务库 SELECT 账号；需要时覆盖独立 Neo4j 写账号。该文件只由显式维护命令加载。Agent 状态库与业务资料库权限分开管理。

从 Git 根目录预览：

```powershell
python -m Agent.scripts.sync_heritage_corpus status
python -m Agent.scripts.sync_heritage_graph
python -m Agent.scripts.sync_heritage_graph --reconcile-current
```

确认预览后执行：

```powershell
python -m Agent.scripts.sync_heritage_corpus sync --apply
python -m Agent.scripts.sync_heritage_graph --apply
python -m Agent.scripts.sync_heritage_graph --reconcile-current --apply
```

语料经校验与索引完成后切换发布指针。普通图谱同步增补事实；`--reconcile-current` 单独清理与当前属性矛盾的导入类别、级别、批次关系，保存预览并在事务内重核，保留人工与历史关系。服务启动和对话不触发导入、清图或重建。

```powershell
python -m Agent.scripts.sync_heritage_corpus evaluate --sample-query "碗碗腔与弦板腔有什么区别"
```

健康检查与检索质量分开验证，题集与复现步骤见[测试说明](tests/README.md)。

## 验证与排障

```powershell
python -m pytest Agent/tests/unit Agent/tests/component Agent/tests/api Agent/tests/contract -q --tb=short -o log_cli=false
```

| 现象 | 先检查 |
| --- | --- |
| 网站连接失败 | Django 代理、Agent live/ready、身份地址与登录状态 |
| 模型额度或鉴权失败 | 当前有效模型配置、厂商额度及端点；修改后重启 |
| 知识能力不可用 | 发布指针、collection、本地模型路径、Neo4j 可达性 |
| 成功但证据为空 | 语料覆盖与相关性；先测召回，再查回答模型 |
| 更新后内容仍旧 | 是否实际人工同步/发布；新 Run 会重读，已保存历史记录保持原样 |

行为约束见[知识访问与人工发布契约](docs/v1.0/05-正式规格/知识访问与人工发布契约.md)。
