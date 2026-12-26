# 非遗问答与旅行规划服务

[平台总览](../README.md) · [平台架构](../docs/architecture.md) · [功能导览](../docs/features.md) · [运行数据](data/README.md) · [测试指南](tests/README.md)

Agent 提供两条服务路径：站点问答在一次请求内完成公开语料检索与作答；智能规划围绕用户会话运行，调用工具、发起结构化提问、支持中断恢复并交付攻略报告。本文件说明入口、本地运行、配置与维护；内部机制见下列文档。

![Agent 总体架构图](docs/assets/diagrams/architecture/overview.svg)

## 文档导航

| 主题 | 文档 |
| --- | --- |
| 分层、装配与依赖边界 | [架构总览](docs/architecture/overview.md) |
| 执行循环、Ask 中断恢复、SSE | [执行循环与恢复](docs/architecture/runtime.md) |
| 上下文装配与模型调用 | [上下文与模型](docs/architecture/context-and-models.md) |
| 数据归属、检查点与生命周期 | [持久化与状态](docs/architecture/persistence.md) |
| 规划流程、工作稿与报告交付 | [智能规划与报告交付](docs/features/planning.md) |
| 问答、语料与图谱检索 | [知识问答与知识检索](docs/features/knowledge.md) |
| 技能与参考资料组织 | [skills/README.md](skills/README.md) |
| 运行数据与备份恢复 | [data/README.md](data/README.md) |
| 测试分层与专项检查 | [tests/README.md](tests/README.md) |

## 入口与职责

| 入口 | 请求 | 服务路径 | 主要实现 |
| --- | --- | --- | --- |
| 悬浮知识问答 | `POST /api/v1/knowledge/answer`（匿名） | 检索 → 证据筛选 → 模型作答 | [knowledge_answer.py](orchestration/knowledge_answer.py) |
| 智能规划 | `/api/v1/threads`、`/threads/{id}/runs` | Run 生命周期 → 执行循环 → 工具与研究 → 工作稿与报告 | [routes.py](api_v1/routes.py)、[persistent_harness.py](runtime/execution/persistent_harness.py) |
| 运行控制 | `/runs/{id}/events`、`/cancel`、`/recover`、`/interactions/{id}/resume` | SSE 事件、取消、执行现场接管、回答恢复 | [routes.py](api_v1/routes.py)、[runtime.md](docs/architecture/runtime.md) |
| 工作稿与报告 | `/threads/{id}/working-plan`、`/plans`、`/artifacts/{id}` | 读取当前工作稿、报告版本与 HTML 正文 | [planning.md](docs/features/planning.md) |
| 健康检查 | `/api/v1/health/live`、`/api/v1/health/ready`、`/api/v1/health/diagnostics` | 存活、就绪与受保护诊断（均在 `/api/v1` 前缀下） | [health.py](api_v1/health.py) |

服务在启动时完成依赖装配（[dev_server.py](bootstrap/dev_server.py)、[composition.py](bootstrap/composition.py)）：模型、身份验证地址、检查点路径与 Agent 专用 MySQL 为必需；知识检索、Neo4j 图谱、地图与天气、MinIO 报告存储按配置装配。未配置的检索工具不会注册，图谱与旅行工具不会暴露；已注册但运行期不可用的知识能力返回明确错误。完整分层与可选能力行为见[架构总览](docs/architecture/overview.md)。

## 站点问答

访客页面右下角的[悬浮助手](../frontend/js/components/knowledge-assistant.js)调用本接口，无需登录、不创建规划会话。接口支持普通 JSON 与 SSE，问题最长 500 字符，可附带最近三轮问答。

| 结果状态 | 含义 |
| --- | --- |
| `answered` | 有公开证据支持的回答，附最多 3 条来源 |
| `not_found` | 已发布语料不足以回答，不附来源；不能据此断言项目或活动不存在 |
| `conversation` | 一般对话，不附非遗来源 |
| 限流与错误 | 并发或频率受限返回 429；检索或模型不可用返回明确错误，不按“没有资料”处理 |

- 检索只使用已发布 revision 且 `scope=public` 的片段；追问仅在存在指代或缺少主体时把上一轮问题拼入检索词（[knowledge_answer.py](orchestration/knowledge_answer.py)）。
- 服务单次任务上限 90 秒，整站由 Nginx 直接转发到 Agent，代理超时为 300 秒。独立开发时 Django 代理的非流式请求读取超时为 100 秒；断开 SSE 会取消匿名问答任务。
- 非流式请求示例（本地独立服务且已启用知识检索；可能产生模型费用）：

```bash
curl -s http://127.0.0.1:8010/api/v1/knowledge/answer \
  -H 'Content-Type: application/json' \
  -d '{"question":"安塞腰鼓有哪些表演特点？","previous_turns":[]}'
```

流式请求将响应头改为 `Accept: text/event-stream` 并加 `-N`；事件以 `content_delta` 增量输出，以 `done` 或 `error` 结束。返回体与状态细节见[知识问答与知识检索](docs/features/knowledge.md#站点问答)。验证入口：[问答接口测试](tests/api/test_knowledge_api.py)、[时限链测试](tests/contract/knowledge/test_knowledge_deadline_chain.py)、[前端结果展示测试](../frontend/tests/unit/knowledge-answer-copy.test.cjs)。

## 智能规划

登录后可进入[个人中心](../frontend/pages/profile.html)的简版对话，或打开[完整工作台](../frontend/pages/agent-workbench.html)查看规划时间线、攻略卡片与历史版本。两种界面复用同一套 `/api/v1` 接口。

一个 Thread 表示一段会话；一次用户提交启动一个 Run。同一 Thread 同时只允许一个活动 Run。模型在一次 Run 中可多次查询、修改工作稿、请求用户回答；关键条件与行程由工作稿工具保存为不可变修订，交付条件满足后生成并保存 HTML 报告版本。

| 操作 | 接口 |
| --- | --- |
| 创建会话、读取转录与历史 | `POST /api/v1/threads`、`GET /threads`、`GET /threads/{id}/transcript` |
| 提交需求、订阅事件 | `POST /threads/{id}/runs`、`GET /runs/{run_id}/events`（SSE，支持 `Last-Event-ID` 或 `after_event_id` 续传） |
| 回答追问、取消、接管 | `POST /runs/{id}/interactions/{iid}/resume`、`POST /runs/{id}/cancel`、`POST /runs/{id}/recover`（仅运行中且工具回执已持久化的边界） |
| 查看工作稿与报告 | `GET /threads/{id}/working-plan`、`GET /plans`、`GET /plans/{plan_id}/reports`、`GET /artifacts/{id}/content`（`?download=1` 下载） |

流程、数据版本与条件约束见[智能规划与报告交付](docs/features/planning.md)；状态机、Ask 与 SSE 见[执行循环与恢复](docs/architecture/runtime.md)。验证入口：[流断开后的取消与续传](tests/api/test_stream_disconnect_authority.py)、[交互恢复](tests/api/test_planning_resume_selection.py)、[检查点恢复](tests/contract/checkpointing/test_checkpoint_resume.py)、[报告结算](tests/contract/report/test_report_settlement.py)。

## 本地开发

整站启动见[平台总览](../README.md#快速开始)。单独调试 Agent 需要 Python 3.11、uv、运行中的 [Django 身份服务](../backend/README.md#本地开发)和 Agent 专用 MySQL 库（固定库名 `heritage_agent_v1`）。从仓库根目录执行：

```bash
cp -n Agent/.env.example Agent/.env
uv sync --project Agent --locked --group dev
```

在 `Agent/.env` 配置模型参数（`LLM_*`）与身份验证地址。通过 `AGENT_DB_HOST`、`AGENT_DB_PORT`、`AGENT_DB_USER`、`AGENT_DB_PASSWORD` 指定 Agent MySQL；宿主机连接 Compose 中的 MySQL 使用端口 3307。`AGENT_CHECKPOINT_DB` 指向 SQLite 检查点文件（模板提供 `Agent/data/runtime/checkpoint.db`）。运行 Chroma 索引相关测试时在同步命令追加 `--group vector-tests`；需要本地向量检索时追加 `--extra knowledge` 并准备[模型与已发布索引](data/README.md#本地路径)。

```bash
uv run --project Agent --no-sync python -m Agent.bootstrap.dev_server
```

默认监听 `127.0.0.1:8010`：FastAPI 文档为 `http://127.0.0.1:8010/api/v1/docs`，健康探针为 `/api/v1/health/live` 与 `/api/v1/health/ready`。探针反映依赖装配状态，模型与外部服务的真实调用需单独验证。使用 Compose 时通过 `https://localhost/api/v1/`（或调试端口 8011）访问。

## 配置与模型

完整配置键与说明见 [Agent/.env.example](.env.example)；进程环境变量优先于 `.env`，不做变量插值。切换模型时修改同一组 `LLM_PROVIDER`、`LLM_MODEL`、`LLM_API_KEY`（自定义端点还需 `LLM_BASE_URL`）并重启。主要配置：

| 配置 | 作用 |
| --- | --- |
| `LLM_PROVIDER`、`LLM_MODEL`、`LLM_API_KEY` | 模型连接必填项；`LLM_BASE_URL` 对已登记厂商可省略（使用默认端点），自定义/兼容通道需显式提供 |
| `LLM_ENABLE_THINKING`、`LLM_REASONING_EFFORT`、`AGENT_STREAM_THINKING` | 推理参数与思考片段投影；`AGENT_STREAM_THINKING` 与是否计算思考相互独立 |
| `AGENT_CHECKPOINT_DB`、`AGENT_USER_MEMORY_DB` | SQLite 检查点与用户长期记忆路径 |
| `AGENT_RUN_*` | 单 Run 核心安全上限（模型步数、工具轮数、墙钟、token、工具超时与重试等）必填；`AGENT_RUN_PLANNING_TOKEN_BUDGET` 及 `AGENT_TOOL_*` 等调优键可选，缺省有默认值 |
| `AGENT_DEV_IDENTITY_VERIFY_URL` | Django 会话校验接口地址 |
| `AGENT_DEV_TRAVEL_PROVIDER_FACTORY` | 启用地图/路线/天气能力的装配入口，内置值为 `Agent.infrastructure.travel.local_assembly:build_local_travel_providers`；同时需 `AMAP_API_KEY`，可选 `AMAP_MCP_ENDPOINT` 与 `WEATHER_API_URL` |
| `NEO4J_URI`、`NEO4J_USER`、`NEO4J_PASSWORD` | Neo4j 图谱连接（在线查询只读） |
| `MINIO_ENDPOINT`、`MINIO_ACCESS_KEY`、`MINIO_SECRET_KEY`、`MINIO_BUCKET` | 报告 HTML 对象存储；未配置时不能发布新报告或读取报告正文 |
| `AGENT_DEV_PUBLISHED_CORPUS_ID`、`AGENT_DEV_KNOWLEDGE_PERSIST_DIR`、`AGENT_DEV_KNOWLEDGE_MODEL_PATH` | 本地开发启用语料检索的三项配置，要么全填、要么全不填 |

密钥、本地配置、日志与真实对话不提交版本控制。

## 知识查询与人工维护

模型在对话中可按需调用两类知识工具：`search_heritage_knowledge` 检索已发布语料并返回可定位证据；`query_heritage_graph` 通过固定模板只读查询 Neo4j 中的项目、地域、类别、朝代与传承关系。两条路径的边界与语义见[知识能力](docs/features/knowledge.md)。

语料与图谱由维护命令人工同步，服务运行与对话不会触发导入或发布。复制 [.env.maintenance.example](.env.maintenance.example) 为 `Agent/.env.maintenance` 并配置业务库只读账号；需要时在其中覆盖独立 Neo4j 写账号。先预览当前状态：

```powershell
python -m Agent.scripts.sync_heritage_corpus status
python -m Agent.scripts.sync_heritage_graph
```

确认目标与预览后，仅执行本次需要的一项：

```powershell
python -m Agent.scripts.sync_heritage_corpus sync --apply
python -m Agent.scripts.sync_heritage_graph --apply
python -m Agent.scripts.sync_heritage_graph --reconcile-current --apply --confirm-target "<NEO4J_URI>"
```

`sync_heritage_graph --apply` 为增量写入（MERGE/SET，不删除）；`--reconcile-current` 清理与当前属性矛盾的类别、级别、批次关系并保留人工与历史关系，清理类操作的 `--apply` 需用 `--confirm-target` 逐字复述 `NEO4J_URI`，且先成功保存预览日志。数据包校验、隔离导入、回滚与索引溯源命令见[知识能力](docs/features/knowledge.md#语料维护与发布)与 [Agent 数据说明](data/README.md)。

## 验证与排障

```powershell
uv run --project Agent --no-sync python -m pytest Agent/tests/unit Agent/tests/api Agent/tests/contract -q --tb=short -o log_cli=false
```

运行 Chroma 索引测试前按 [tests/README.md](tests/README.md) 以 `--group vector-tests` 同步依赖；更多分层、隔离 MySQL 与本地知识质量检查见 [tests/README.md](tests/README.md)。

| 现象 | 先检查 |
| --- | --- |
| 网站连接失败 | Nginx 路由与协议（整站）或 Django 同源代理（独立开发）；再查 `/api/v1/health/ready` 与会话登录态 |
| 模型额度或鉴权失败 | 当前使用的 `LLM_*` 配置、厂商状态与端点；修改后重启 |
| 知识能力不可用 | 发布指针、Chroma 目录、本地嵌入模型路径与 Neo4j 连通性 |
| 回答状态为资料不足 | 已发布语料覆盖与检索相关性；先测检索再看回答模型 |
| 更新资料后对话仍引用旧内容 | 是否执行并发布了新的语料 revision；发布/下架在下一次装配生效，需重启 Agent 确认；已保存的会话记录保持原样 |
| 回答恢复失败 | Run 是否仍处于等待交互、交互标识与答案是否一致、原执行时限是否已过 |
