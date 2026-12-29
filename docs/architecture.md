# 平台架构

浏览器通过一个 HTTPS 站点访问访客网站和管理后台。Django 负责账号与业务内容，FastAPI 提供非遗问答和旅行规划。两个服务共用登录身份，分别管理业务数据与规划数据。

## 部署拓扑

![系统部署拓扑图](assets/diagrams/deployment/compose.svg)

Nginx 提供静态页面并按请求路径选择服务。开发环境挂载源码，便于调试。部署环境使用预先构建的镜像，只有网关发布端口。具体命令见 [Docker 环境](../docker/README.md)。

## Nginx 路由

- `/` → `/srv/frontend`　多页静态站，`try_files` 找不到返回 404，不回退到首页；HTML 不缓存。

- `/static/`、`/media/` → 后端静态卷、媒体目录　只读别名，缓存 7 天；`/media/` 经 `auth_request` 调用 Django 媒体访问校验接口（隐藏禁用账号/不可见创作媒体），并带 `nosniff` 与 CSP 沙箱头。

- `/api/v1/` → `agent:8010`　关闭代理缓冲与缓存，读写超时 300 秒，保证 SSE 增量及时到达。

- `/api/` → `backend:8000`　业务接口，禁用缓存。

- `/api/admin/`、`/admin/` → `backend:8000`　仅放行回环与私有网段来源，其余拒绝。

- `/vue-admin/` → `/srv/admin-static/`　管理后台 SPA，回退 `index.html`，缓存 1 天；同样仅允许本机/私网来源。

- `/health` → `backend:8000`　Django 健康检查。

- `/50x.html` → `/srv/errors`　网关错误页。

管理入口同时受到网络范围和账号权限限制。Compose 默认绑定回环地址。改变监听地址时应重新核对可访问网段、反向代理和防火墙规则。

## 跨服务身份与访问校验

匿名问答不依赖登录。用户打开旅行规划会话时，Agent 需要确认两件事，当前请求来自谁，以及此人能否访问指定资源。

![跨服务身份认证时序图](assets/diagrams/architecture/identity.svg)

1. **验证会话**　Agent 仅向 Django 转发 `Cookie`、`X-CSRFToken`、`Origin` 和 `Referer`。`/api/agent-auth/verify/` 通过 GET 校验会话，通过 POST 额外校验 CSRF。客户端不能通过 `X-Actor-User-Id` 指定身份。
2. **检查归属**　Agent 使用 Django 返回的 `user_id` 校验会话、任务、计划与报告。用户名只用于展示。会话不存在或已删除返回 404，访问他人会话返回 403。
3. **读取收藏**　`/api/agent-auth/favorites/` 仅返回用户标识与获准读取的项目摘要，包括名称、类别、地区、图片和公开状态。

单独运行 Django 时，`/api/v1/` 由同源代理连接 `CANONICAL_AGENT_SERVICE_URL`，上游不可用时返回 503。代理透传事件流，非流式问答的读取超时为 100 秒。

## 数据归属与边界

### Django 业务数据

MySQL `heritage_db` 保存非遗档案、账号、收藏、浏览历史、社区内容和审核记录。Redis 处理验证码、限流与缓存，上传文件位于 `backend/media/`。

### Agent 规划和知识数据

- **MySQL**　`heritage_agent_v1` 保存对话、运行事件、研究记录、行程修订、攻略元数据、可编辑章节和语料发布记录。
- **SQLite**　保存执行检查点及工具回执。跨会话偏好随 Agent MySQL 持久化。
- **Chroma 与 Neo4j**　分别提供向量检索和项目关系查询。
- **MinIO**　按版本保存完整 HTML 攻略。

### 数据变动的影响

**更新项目档案**后，网站可以读取新的业务记录。问答与规划使用的知识资产需要单独[同步与发布](../Agent/docs/features/knowledge.md#语料维护与发布)。在线请求不会从业务库重新构建索引。

**禁用账号**撤销会话并隐藏用户内容，保留原有数据。**删除规划对话**涉及另一组数据，服务会先限制访问，再处理相关执行记录。具体范围见 [Agent 数据生命周期](../Agent/docs/architecture/persistence.md)。

![账号与规划对话数据生命周期图](assets/diagrams/data/lifecycle.svg)

## 接口与协议文档

Django 采用会话认证和页码分页，各视图分别声明权限。[业务接口分组](../backend/README.md)列出了常用路径。Agent 在 `/api/v1/docs` 提供交互式文档，接口定义位于 `/api/v1/openapi.json`。

- 服务检查使用 `/health` 和 `/api/v1/health/live`。`/api/v1/health/ready` 在依赖未就绪时返回 503，`/api/v1/health/diagnostics` 需要登录。
- Agent 错误响应包含 `code`、`message`、`retryable`、`details`、`run_id` 和 `correlation_id`。
- [问答协议](../Agent/docs/features/knowledge.md#站点问答)定义回答状态和来源。[规划协议](../Agent/docs/architecture/runtime.md)定义任务控制、事件序号和断线续传。
