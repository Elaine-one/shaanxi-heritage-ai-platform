# 非遗问答与旅行规划服务

[平台总览](../README.md) · [业务服务](../backend/README.md) · [运行数据](data/README.md) · [测试指南](tests/README.md)

访客通过网站上的悬浮助手查询非遗资料。登录后，可以进入旅行工作台提出出行需求、调整行程并生成 HTML 攻略。FastAPI 提供请求和事件流接口，LangGraph 管理执行状态，用户身份由 Django 校验。

## 本地开发

完整部署见[整站启动](../README.md#快速开始)。单独调试服务时，使用 Python 3.11 和 uv，从仓库根目录运行。先准备 [Django 身份服务](../backend/README.md#本地开发)和 Agent 专用 MySQL 数据库。

```bash
cp -n Agent/.env.example Agent/.env
uv sync --project Agent --locked --group dev
```

根据[配置模板](.env.example)填写模型参数，并通过 `AGENT_DB_HOST`、`AGENT_DB_PORT`、`AGENT_DB_USER`、`AGENT_DB_PASSWORD` 指定状态库连接。库名固定为 `heritage_agent_v1`，不能指向 Django 业务库。数据库参数见[配置读取器](infrastructure/persistence/config.py)。宿主机连接 Compose 中的 MySQL 时使用端口 3307。需要本地向量检索时，在同步命令末尾追加 `--extra knowledge`，并准备[模型和已发布索引](data/README.md)。

```bash
uv run --project Agent --no-sync python -m Agent.bootstrap.dev_server
```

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

```mermaid
flowchart LR
    ui["网站与工作台"] --> api["FastAPI"]
    api --> run["执行内核"]
    run --> read["检索与研究"]
    run --> plan["行程工作稿"]
    plan --> report["HTML 攻略"]
    run -->|进度与提问| ui
```

模型按任务选择工具和提问时机。执行内核约束调用预算与权限，负责保存状态并处理恢复。工具返回的原始结果由[研究记录](tools/research_records.py)保留，供后续步骤核对。

1. [HTTP 入口](api_v1/routes.py)校验登录和会话归属，为消息创建 Run。工作台通过 SSE 查看进度，通过 Transcript 恢复正文。
2. [执行内核](runtime/loop/agent_kernel/steps.py)控制调用预算、工具调度、提问暂停和终止。[模型适配器](runtime/model_provider.py)处理供应方协议及用量，[上下文投影](context/step_context.py)为每次调用选取所需历史和研究引用。
3. 规划工具保存带版本的工作稿。攻略以工作稿和出行条件版本为输入，发布后形成独立的 HTML 成果。对话、规划快照和下载入口读取对应的服务端结果。

交付状态、版本冲突和恢复行为见[攻略协作与交付契约](docs/v1.0/05-正式规格/攻略协作与交付契约.md)。

## 知识查询与人工维护

浏览首页、名录、项目详情、地图、资讯、政策和论坛时，点击右下角的悬浮角色即可提问。找到相关资料后，可在回答下展开出处。旅行规划从个人中心进入工作台，需要登录。

问答与规划共用以下查询能力：

- `search_heritage_knowledge`：已发布语料的词面/向量召回、融合、去重及相关性筛选，返回可定位原文。
- `query_heritage_graph`：固定参数化模板，读取项目详情、邻近、地域、类别/级别关联、传承人与师承路径。直线距离不代表车程；历史朝代关联不能直接证明起源年代。
- 规划与报告复用图谱项目接口，不回源业务 MySQL。模型按任务选择能力，Harness 管理权限、预算、执行与证据记录。

复制 [.env.maintenance.example](.env.maintenance.example)为 `Agent/.env.maintenance`，配置业务库 SELECT 账号；需要时覆盖独立 Neo4j 写账号。该文件只由显式维护命令加载。Agent 状态库与业务资料库权限分开管理。

以下命令均在仓库根目录执行，`python` 指 Agent 虚拟环境中的解释器。先预览当前状态：

```powershell
python -m Agent.scripts.sync_heritage_corpus status
python -m Agent.scripts.sync_heritage_graph
python -m Agent.scripts.sync_heritage_graph --reconcile-current
```

以下操作会写入索引或图谱。先核对目标和预览结果，仅执行本次维护所需的一项：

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
| 网站连接失败 | Compose 检查 Nginx 路由，独立开发检查 Django 代理，再核对 Agent 就绪状态和登录身份 |
| 模型额度或鉴权失败 | 当前有效模型配置、厂商额度及端点；修改后重启 |
| 知识能力不可用 | 发布指针、collection、本地模型路径、Neo4j 可达性 |
| 成功但证据为空 | 语料覆盖与相关性；先测召回，再查回答模型 |
| 更新后内容仍旧 | 是否实际人工同步/发布；新 Run 会重读，已保存历史记录保持原样 |

进一步阅读：[技能组织](skills/README.md) · [测试说明](tests/README.md) · [知识访问与人工发布契约](docs/v1.0/05-正式规格/知识访问与人工发布契约.md)。

## 授权

本模块用于作品展示。使用范围与例外见[根目录权利声明](../LICENSE)，第三方内容适用各自条款。
