# 平台架构与部署

[平台总览](../README.md) · [功能与界面导览](features.md) · [工程指南](engineering.md) · [Docker 环境说明](../docker/README.md) · [Agent 架构](../Agent/docs/architecture/overview.md)

本文说明平台各服务与数据存储的边界、Docker Compose 部署拓扑、Nginx 路由、跨服务身份校验、接口文档入口与数据归属。模块内部实现见各模块 README；Agent 的执行机制见 [Agent 文档](../Agent/README.md)。

## 服务边界

| 组件 | 目录 | 职责 | 主要数据 |
| --- | --- | --- | --- |
| 访客网站 | [`frontend/`](../frontend/) | 多页 HTML/CSS/JS：名录、地图、资讯、政策、论坛、创作中心、个人中心、工作台、悬浮问答 | 无独立数据库，经 `/api/` 与 `/api/v1/` 访问服务 |
| 管理后台 | [`admin-frontend/`](../admin-frontend/) | Vue 3 SPA（`/vue-admin/`）：内容维护、社区治理、用户管理 | 由 Django 管理 API 读写业务库 |
| 业务服务 | [`backend/`](../backend/) | Django REST Framework：业务接口、用户与会话、管理 API、社区审核、Agent 身份校验桥 | MySQL `heritage_db`、Redis |
| 智能助手 | [`Agent/`](../Agent/) | FastAPI：匿名知识问答、会话式规划、工具与研究、报告交付 | MySQL `heritage_agent_v1`、SQLite、Chroma、Neo4j、MinIO |
| 网关 | [`docker/nginx/`](../docker/nginx/) | HTTPS 终止、静态文件、API 转发、SSE 透传、管理面访问限制 | 证书与日志 |

仓库还提供 Django 内置管理后台（`/admin/`）用于超级管理员维护数据，与 `/vue-admin/` 管理后台并存；业务接口与管理后台共用 Django 会话和权限体系。Agent 在线服务不直接访问业务 MySQL，也不导入 Django ORM；它通过 Django 提供的 `/api/agent-auth/` 接口验证会话与读取收藏，语料与图谱维护命令另以只读账号从业务库同步。

## 部署拓扑

Docker Compose 把共享定义（`docker/compose.yaml`）、开发叠加（`docker/compose.dev.yaml`）与部署叠加（`docker/compose.deploy.yaml`）分开。开发叠加复用镜像并挂载源码；部署叠加只使用镜像、不暴露内部端口。完整说明见 [Docker 环境说明](../docker/README.md)。

```mermaid
flowchart TB
    accTitle: Docker Compose 容器拓扑与数据卷
    accDescr: Nginx 是唯一对外入口，监听 80 并跳转到 443，提供访客网站与管理端静态文件，把 /api/、/api/admin/、/admin/ 与 /health 转发给后端容器，把 /api/v1/ 转发给 Agent 容器。后端连接 MySQL 与 Redis；Agent 连接同一 MySQL 实例中的独立库、Neo4j 与 MinIO，并调用后端身份接口。MySQL、Neo4j、MinIO 分别使用命名卷或宿主目录持久化。
    browser["浏览器<br/>https://localhost"]
    subgraph compose["Docker Compose · 项目 shaanxi-heritage"]
        nginx["nginx:1.27-alpine<br/>80 → 301 → 443 · TLS 1.2/1.3"]
        web["backend<br/>Django + gunicorn（部署）"]
        agent["agent<br/>FastAPI + uvicorn"]
        mysql[("mysql:8.0<br/>heritage_db · heritage_agent_v1")]
        redis["redis:7-alpine<br/>缓存 · 验证码 · 限流（无持久卷）"]
        neo4j[("neo4j:5")]
        minio[("minio<br/>bucket heritage-reports")]
    end
    assets["静态资源<br/>frontend/ · admin_static<br/>开发逐项挂载 / 部署烘入镜像"]
    browser -->|HTTPS| nginx
    nginx -->|静态站点 /vue-admin/| assets
    nginx -->|/api/ · /api/admin/ · /admin/ · /health| web
    nginx -->|/api/v1/（SSE 不缓冲）| agent
    web --> mysql
    web --> redis
    agent -->|heritage_agent_v1| mysql
    agent --> neo4j
    agent --> minio
    agent -->|/api/agent-auth/ 校验| web
```

| 服务 | 镜像 | 开发叠加端口（仅 127.0.0.1） | 数据与持久化 | 健康检查 |
| --- | --- | --- | --- | --- |
| `mysql` | `mysql:8.0` | `3307 → 3306` | 命名卷 `mysql-data`；首次初始化创建 `heritage_db` 与 `heritage_agent_v1` | 应用账号真实登录查询 |
| `redis` | `redis:7-alpine` | `6379 → 6379` | 无持久卷（缓存、验证码、限流计数） | — |
| `neo4j` | `neo4j:5` | `7474`、`7687` | 命名卷 `neo4j-data` | — |
| `minio` | `minio/minio:latest` | `9000`、`9001` | 命名卷 `minio-data`；`heritage-reports` 桶由 Agent 首次写入时创建 | — |
| `init-permissions` | `alpine:3.20` | — | 一次性调整可写目录所有者到 10001，不改只读资产 | 执行完成即退出 |
| `agent` | 由 `docker/agent/Dockerfile` 构建 | `8011 → 8010` | 挂载 `Agent/data`、`Agent/logs`；源码开发挂载 | `GET /api/v1/health/ready` |
| `backend` | 由 `docker/backend/Dockerfile` 构建 | `8001 → 8000` | 挂载 `backend/media`、`backend/logs`；命名卷 `backend-staticfiles` | `GET /health` |
| `nginx` | 开发用 `nginx:1.27-alpine`；部署由 `docker/nginx/Dockerfile` 构建 | `80`、`443`（默认仅回环） | 只读挂载证书、静态文件卷与媒体目录；日志卷 `nginx-logs` | — |

开发与部署的关键差别：

- **开发叠加**：Agent 与 Backend 从本机源码挂载运行（Agent 需重启加载源码，Backend 使用 `runserver` 自动重载）；Nginx 逐项挂载宿主前端静态文件/目录（`index.html`、`pages/`、`css/`、`js/`、`lib/`）、`docker/nginx/` 配置与 `backend/admin_static/`；镜像内安装的知识依赖由 `INSTALL_KNOWLEDGE` 决定。
- **部署叠加**：`restart: always`，不 `build`、不挂载源码，除 Nginx 外不发布任何端口；后端以 `migrate → collectstatic → gunicorn` 启动，登录限流强制开启；Nginx 镜像烘入配置、访客前端、错误页与管理端构建产物。默认只绑定 `127.0.0.1:80/443`，对外监听需在根 `.env` 设置 `HERITAGE_BIND_ADDRESS=0.0.0.0` 并自行配置防火墙或反向代理。
- **Compose 配置约束**：[check_compose.py](../.github/scripts/check_compose.py) 静态校验开发叠加必须含构建与调试端口、部署叠加禁止构建与源码挂载、必须固定 `DJANGO_SETTINGS_MODULE` 与限流开关等；CI 的 `packaging` 任务执行该检查。

## Nginx 路由

路由定义在 [locations.conf](../docker/nginx/locations.conf)，由开发挂载与部署镜像共用：

| 前缀 | 目标 | 说明 |
| --- | --- | --- |
| `/` | `/srv/frontend` | 多页静态站，`try_files` 找不到返回 404，不做 SPA 回退；HTML 不缓存 |
| `/static/`、`/media/` | 后端静态卷、媒体目录 | 只读别名，缓存 7 天；`/media/` 经 `auth_request` 调用 Django 媒体闸门（隐藏禁用账号/不可见创作媒体），并带 `nosniff` 与 CSP 沙箱头 |
| `/api/v1/` | `agent:8010` | 关闭代理缓冲与缓存，读写超时 300 秒，保证 SSE 增量及时到达 |
| `/api/` | `backend:8000` | 业务接口，禁用缓存 |
| `/api/admin/`、`/admin/` | `backend:8000` | 仅放行回环与私有网段来源，其余拒绝 |
| `/vue-admin/` | `/srv/admin-static/` | 管理后台 SPA，回退 `index.html`，缓存 1 天；同样仅允许本机/私网来源 |
| `/health` | `backend:8000` | Django 健康检查 |
| `/50x.html` | `/srv/errors` | 网关错误页 |

管理面的“仅本机”首先由 Compose 把端口绑定在 `127.0.0.1` 保证，Nginx 的 `allow` 名单是第二层限制。若把绑定地址改为 `0.0.0.0`，这些管理入口会对局域网可达，需要额外防火墙或鉴权。

## 跨服务身份与访问校验

访客网站与管理后台的登录态保存在 Django 会话 Cookie 中。Agent 的规划接口要求登录；匿名知识问答与 `/api/v1/health/live`、`/ready` 探针不需要会话。

```mermaid
sequenceDiagram
    accTitle: 登录态在业务服务与规划服务之间的传递
    accDescr: 用户在 Django 完成登录并获得会话 Cookie。访问规划接口时，Agent 收到 Cookie 后先调用 Django 验证接口判定会话，非安全方法再经 Django 校验 CSRF，随后按用户校验 Thread、Run 与资源归属。校验失败返回错误且不启动执行。
    participant B as 浏览器
    participant N as Nginx
    participant D as Django
    participant A as Agent
    B->>N: 登录（POST /api/auth/login/）
    N->>D: 业务认证
    D-->>B: 返回会话 Cookie
    B->>N: 规划请求（/api/v1/...，携带 Cookie）
    N->>A: 转发 Cookie 与 CSRF 相关请求头
    A->>D: GET /api/agent-auth/verify/
    D-->>A: 返回 user_id 或 401
    opt 非安全方法
        A->>D: POST /api/agent-auth/verify/（校验 CSRF）
        D-->>A: 通过或 403
    end
    A->>A: 校验 Thread、Run、计划与报告归属
    alt 身份与资源有效
        A-->>B: 返回结果或 SSE 事件流
    else 未登录、校验失败或无权访问
        A-->>B: 返回 401 / 403 / 404，不启动执行
    end
```

- **身份桥**：Django 的 [agent_auth.py](../backend/heritage_api/api/agent_auth.py) 返回最小用户标识 `user_id` 与仅供展示的自身 `username`（Agent 侧读取为 `display_name`，不参与鉴权）；`GET` 只判定会话，`POST` 经 Django 真实 CSRF 校验。Agent 侧 [auth.py](../Agent/api_v1/auth.py) 只转发 `cookie`、`x-csrftoken`、`origin`、`referer` 白名单请求头，并拒绝客户端自报的 `X-Actor-User-Id`。
- **收藏桥**：`GET /api/agent-auth/favorites/` 顶层返回 `user_id` 与 `favorites` 数组；收藏项仅含 allow-list 字段（项目标识、名称、类别、地区、图片与公开状态），不返回完整账号或业务行。
- **资源归属**：Thread、Run、计划与报告均按 `user_id` 校验；会话不存在或已删除返回 404，非所有者访问返回 403（[routes.py](../Agent/api_v1/routes.py)）。管理后台的路由守卫只控制界面，管理权限由 Django 管理 API 独立校验。
- **独立开发代理**：不使用 Nginx 时，Django 通过 [canonical_proxy.py](../backend/heritage_api/api/canonical_proxy.py) 把 `/api/v1/` 转发到 `CANONICAL_AGENT_SERVICE_URL`；上游未配置或异常统一返回 503，不回退旧服务。SSE 响应透传并带 `X-Accel-Buffering: no`，非流式问答代理读超时 100 秒（低于 gunicorn 的 120 秒）。

## 数据归属与边界

| 存储 | 归属与内容 | 必需性 | 备份与恢复 |
| --- | --- | --- | --- |
| MySQL `heritage_db` | Django：非遗项目、用户与档案、收藏、浏览历史、资讯、政策、创作、论坛、举报、操作日志 | 必需 | 业务数据自行准备与备份 |
| MySQL `heritage_agent_v1` | Agent：Thread、转录、Run、事件、计划与修订、报告元数据、研究记录、语料发布元数据、生命周期台账 | 必需 | 与 SQLite 检查点同时备份；见 [Agent 持久化](../Agent/docs/architecture/persistence.md) |
| Redis | Django：验证码、登录限流与锁定、缓存、浏览量计数 | 认证相关接口必需 | 可清空重建；不可用时认证与限流接口按 fail-closed 返回 503 |
| SQLite 检查点库 | Agent：LangGraph 执行现场、工具与阶段回执、执行文件锁 | 执行恢复必需 | 停写后一致性备份；由 `AGENT_CHECKPOINT_DB` 指定 |
| SQLite 用户记忆 | Agent：按用户保存的偏好与事实 | 可选 | 随 `Agent/data` 绑定目录备份（检查点库所在目录）；丢失只影响个性化 |
| Chroma | Agent：已发布语料的切块与向量，按 revision 命名集合 | 知识问答必需 | 可由业务库语料重建并发布新 revision |
| Neo4j | Agent：非遗项目、地区、类别、级别与传承关系图谱 | 图谱查询必需 | 可重新同步；在线查询只读并排除下架节点 |
| MinIO | Agent：报告 HTML 正文（`heritage-reports`） | 报告发布与读取必需 | 与 MySQL 同批备份；对象带内容哈希校验 |
| 本地文件 | 上传媒体 `backend/media/`、静态文件卷、Agent spill/logs、Nginx 日志 | 媒体与运行必需 | 媒体需备份 |

所有存储的地址与凭据来自根 `.env` 与各服务 `.env`，模板见 [.env.example](../.env.example)、[backend/.env.example](../backend/.env.example)、[Agent/.env.example](../Agent/.env.example)。数据库迁移只建立表结构；项目名录、知识语料、向量索引、图谱内容和账号需自行准备。

## 接口与协议文档

- **Agent（FastAPI）**：运行时自动生成 OpenAPI 文档，开发环境访问 `http://127.0.0.1:8010/api/v1/docs` 与 `/api/v1/openapi.json`（ReDoc 关闭）。完整路由定义在 [routes.py](../Agent/api_v1/routes.py) 与 [planning_routes.py](../Agent/api_v1/planning_routes.py)。手写文档只补充 schema 无法表达的语义：
  - 鉴权与资源归属：见上一节；
  - SSE 帧格式、事件类型、心跳与续传：[执行循环与恢复](../Agent/docs/architecture/runtime.md#sse-事件流)；
  - 限流、时限、回答状态与来源：[知识问答](../Agent/docs/features/knowledge.md#站点问答)；
  - 规划工作稿、报告操作与版本：[智能规划与报告交付](../Agent/docs/features/planning.md)；
  - 错误结构：统一为 `{code, message, retryable, details, run_id, correlation_id}`，状态码限定在 401/403/404/409/410/422/429/500/502/503，见 [errors.py](../Agent/api_v1/errors.py)。
- **业务服务（Django REST Framework）**：当前没有 OpenAPI/Swagger/ReDoc 端点，路由按职责整理在 [backend/README.md](../backend/README.md) 与 [urls.py](../backend/heritage_api/urls.py)、[forum_urls.py](../backend/heritage_api/forum_urls.py)。DRF 使用 `SessionAuthentication` 与页码分页，权限由各视图显式声明，没有全局默认权限类。
- **健康检查**：Django `GET /health`；Agent `GET /api/v1/health/live`、`/api/v1/health/ready`（匿名，ready 聚合 MySQL 持久层探针，未就绪返回 503）与 `/api/v1/health/diagnostics`（需登录）。
- **前端请求入口**：访客网站经同源 `/api/` 访问业务接口、经 `/api/v1/` 访问 Agent；管理后台经 `/api/admin/` 访问管理 API。

## 维护面

以下维护命令不属于在线请求链路，由人工显式执行并需单独的数据权限：

- 语料同步与发布：`Agent/scripts/sync_heritage_corpus.py`（`status` / `sync` / `evaluate`）；
- 图谱同步：`Agent/scripts/sync_heritage_graph.py`（默认预览，`--apply` 写入）；
- 数据包校验、隔离导入与回滚：`Agent/scripts/base_data_pack.py`、`index_provenance.py`；
- 根 `scripts/`：隔离测试 MySQL（`harness_test_mysql.py`）、本地证书（`generate-local-cert.sh`）与本地数据辅助脚本，说明见 [工程指南](engineering.md#维护脚本)。

## 相关文档

- [功能与界面导览](features.md)
- [工程指南：运行环境、数据更新与验证](engineering.md)
- [Docker 环境说明](../docker/README.md)
- [Agent 架构总览](../Agent/docs/architecture/overview.md)
- [Agent 持久化与状态](../Agent/docs/architecture/persistence.md)
- [backend/README.md](../backend/README.md) · [frontend/README.md](../frontend/README.md) · [admin-frontend/README.md](../admin-frontend/README.md)
