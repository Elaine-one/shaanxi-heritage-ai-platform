# Django 业务服务

[平台总览](../README.md) · [平台架构](../docs/architecture.md) · [工程指南](../docs/engineering.md) · [访客网站](../frontend/README.md) · [管理后台](../admin-frontend/README.md) · [Agent 服务](../Agent/README.md)

Django 和 Django REST Framework 管理非遗项目、用户身份、内容发布与社区互动。业务数据存储在 MySQL，Redis 用于缓存、验证码与登录限流。跨模块的部署拓扑、身份传递与数据归属见[平台架构与部署](../docs/architecture.md)；本文件说明 Django 模块自身的入口、开发与测试。

## 服务入口

| 路径 | 职责 | 实现 |
| --- | --- | --- |
| `/api/` | 名录、地图配置、资讯、政策及个人数据 | [业务路由](heritage_api/urls.py) |
| `/api/auth/` | 注册、登录、退出、验证码与密码重置 | [用户认证](heritage_api/api/auth/) |
| `/api/forum/` | 帖子、评论和社区互动 | [论坛路由](heritage_api/forum_urls.py) |
| `/api/admin/` | 管理端身份、内容管理、社区治理与操作记录 | [管理接口](heritage_api/api/admin/)、[内容管理](heritage_api/api/admin/content.py) |
| `/api/agent-auth/` | 校验 Agent 请求的会话、按授权读取用户收藏 | [身份接口](heritage_api/api/agent_auth.py) |
| `/api/v1/` | 独立开发时同源代理到 Agent；整站由 Nginx 直接转发 | [同源代理](heritage_api/api/canonical_proxy.py) |
| `/admin/` | Django 内置管理后台（超级管理员） | [站点路由](heritage_project/urls.py) |
| `/vue-admin/` | 管理后台静态入口；整站由 Nginx 提供，Django 开发路由兜底 | [站点路由](heritage_project/urls.py) |
| `/health` | 服务健康检查 | [站点路由](heritage_project/urls.py) |

API 鉴权使用 Django 会话与 CSRF；DRF 仅配置 `SessionAuthentication` 与页码分页，权限由各视图显式声明，没有全局默认权限类。当前未提供 OpenAPI/Swagger/ReDoc 端点，路由以本表、代码与测试为准；Agent 的 OpenAPI 文档入口见[平台架构](../docs/architecture.md#接口与协议文档)。

个人资料仅提供 `/api/profile/me/`（GET）、`/api/profile/update_profile/`（PATCH）、`/api/profile/upload-avatar/` 与 `/api/profile/clear-avatar/`（POST）；历史 `/api/clear-avatar/` 与 `/api/delete-account/` 已退役，账号管理统一使用管理端禁用/启用（不提供物理删号）。`/api/analytics/` 仅 GET、`/api/export-data/` 仅 POST，错误方法返回 405 且无副作用。

整站部署时，[Nginx](../docker/nginx/locations.conf) 将 `/api/v1/` 直接交给 Agent。独立开发时，[同源代理](heritage_api/api/canonical_proxy.py)通过 `CANONICAL_AGENT_SERVICE_URL` 连接 Agent。代理返回 503 时，先检查上游地址和 Agent 就绪状态。

## 业务数据关系

![核心业务数据库实体关系图](../docs/assets/diagrams/data/business-entities.svg)

图中分别展示名录与用户互动、论坛与创作的主要关系。智能规划的会话、行程和报告使用独立的 [Agent 数据库](../Agent/docs/architecture/persistence.md)。

## 本地开发

首次运行整站请按[根目录说明](../README.md#快速开始)操作。以下步骤用于单独调试 Django，需要 Python 3.11、uv、MySQL 和 Redis。Linux 环境构建 mysqlclient 还需要 MySQL 客户端开发库和 pkg-config。

从仓库根目录执行：

```bash
cd backend
uv sync --locked --group dev
cp -n .env.example .env
```

按[配置模板](.env.example)设置 `DJANGO_SECRET_KEY` 和 `BAIDU_MAP_AK`。直接运行时，需在进程环境或 `backend/.env` 中补齐数据库和 Redis 连接参数，根目录的 Compose 配置不会自动注入。

| 依赖 | 配置 | 连接说明 |
| --- | --- | --- |
| MySQL | `DB_HOST`、`DB_PORT`、`DB_NAME`、`DB_USER`、`DB_PASSWORD` | 默认端口 3306，宿主机连接 Compose 中的 MySQL 时使用 3307 |
| Redis | `REDIS_HOST`、`REDIS_PORT`、`REDIS_PASSWORD`、`REDIS_DB` | 使用与目标实例匹配的口令 |
| Agent | `CANONICAL_AGENT_SERVICE_URL` | 本地独立进程默认监听 8010，Compose 映射到宿主机 8011 |

先确认目标是已创建的开发数据库。在 `backend/` 下检查并应用迁移，然后启动服务。

```bash
uv run --locked python manage.py check
uv run --locked python manage.py migrate --plan
uv run --locked python manage.py migrate
uv run --locked python manage.py runserver 127.0.0.1:8000
```

通过 [健康检查](http://127.0.0.1:8000/health) 确认服务响应。迁移只负责建立表结构；[历史数据导入命令](heritage_api/management/commands/import_heritage_data.py)已停用并显式报错，项目资料需通过管理后台或自行准备的数据导入。

## 测试

以下命令适用于 Bash，在 `backend/` 下执行。临时环境变量只供本次测试使用。[测试配置](heritage_project/test_settings.py)使用 SQLite 内存库，测试通过后仍需单独验证真实 MySQL、Redis 与外部服务的连接。

```bash
DJANGO_SECRET_KEY=ci-test-secret-key BAIDU_MAP_AK=ci-test-baidu-ak ALLOWED_HOSTS=localhost,127.0.0.1 \
  uv run --locked python manage.py test tests --settings=heritage_project.test_settings
```

[测试目录](tests/)涵盖管理权限、内容展示、用户创作、会话校验及代理行为。调试单个场景时，可将测试标签替换为 `tests.test_agent_auth_verify` 等模块路径。

### 跨服务测试

[会话与事件流测试](tests/test_canonical_stack_http.py)要在同一个 Python 进程内导入 Django 与 Agent，默认跳过。请使用同时具备两套依赖的隔离环境，沿用上面的测试配置，单独运行：

```bash
DJANGO_SECRET_KEY=ci-test-secret-key BAIDU_MAP_AK=ci-test-baidu-ak ALLOWED_HOSTS=localhost,127.0.0.1 \
  CANONICAL_STACK_TESTS=1 python manage.py test tests.test_canonical_stack_http --settings=heritage_project.test_settings
```

该测试验证 Django 会话、CSRF 校验与 Agent HTTP/SSE 的协作，不覆盖 Nginx、真实浏览器或外部模型。
