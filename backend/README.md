# Django 业务服务

Django 和 Django REST Framework 为访客网站与管理后台提供业务接口。两套前端共用账号、项目档案和内容审核状态。旅行规划服务通过 Django 校验身份和读取获准访问的收藏，独立保存对话与行程。

## 业务数据关系

非遗项目连接分类、地区和用户收藏。论坛围绕帖子与评论组织互动，创作中心则按作品管理发布和审核状态。打开详情与记录浏览分为两次请求，重复获取详情不会自动增加浏览量。

![核心业务数据库实体关系图](../docs/assets/diagrams/data/business-entities.svg)

## 接口分组

| 路径 | 功能 |
| --- | --- |
| `/api/` | 名录、地图配置、资讯、政策与个人数据 |
| `/api/auth/` | 注册、登录、退出、验证码与密码重置 |
| `/api/profile/` | 查看与编辑个人资料、更换或清除头像 |
| `/api/forum/` | 帖子、评论与社区互动 |
| `/api/admin/` | 内容维护、社区治理、账号管理与操作记录 |
| `/api/agent-auth/` | 校验规划会话身份、提供用户收藏 |
| `/health` | 检查服务是否响应 |

接口使用 Django 会话认证，各视图分别检查权限。登录后的写请求还需携带 CSRF 令牌。管理端通过禁用和启用账号控制访问，保留原有内容及审核状态。

整站环境由 Nginx 将 `/api/v1/` 直接转发给 Agent。独立开发时由 Django 代理，若返回 503，检查 `CANONICAL_AGENT_SERVICE_URL` 和 Agent 就绪状态。

## 目录结构

```text
backend/
├── manage.py         # 启动与迁移
├── heritage_project/ # 站点配置与路由
├── heritage_api/     # 业务应用
│   ├── api/          # 请求与权限
│   ├── serializers/  # 输入与响应校验
│   ├── services/     # 业务逻辑
│   ├── models/       # 数据表定义
│   ├── migrations/   # 数据库结构变更
│   └── management/   # 管理命令
├── static/           # 静态资源
└── tests/            # 业务接口测试
```

用户上传与目录资源分区存放在 `media/`。项目、认定及相关实体的查询约定见[业务目录与数据关系](../docs/data-design.md)。`admin_static/` 由管理后台构建生成。

## 本地开发

首次运行整站请按[根目录说明](../README.md#快速开始)操作。以下步骤用于单独调试 Django，需要 Python 3.11、uv、MySQL 和 Redis。Linux 环境构建 mysqlclient 还需要 MySQL 客户端开发库和 pkg-config。

以下命令从仓库根目录开始。

```bash
cd backend
uv sync --locked --group dev
cp -n .env.example .env
```

按[配置模板](.env.example)设置 `DJANGO_SECRET_KEY`。使用百度底图时另设浏览器端 `BAIDU_MAP_AK` 并授权使用域名，留空时仍可浏览项目列表和详情，地图区域提示暂不可用。直接运行时，需在进程环境或 `backend/.env` 中补齐数据库和 Redis 连接参数，根目录的 Compose 配置不会自动注入。

- **MySQL**　默认端口 3306，宿主机连接 Compose 中的 MySQL 时使用 3307。

  `DB_HOST`、`DB_PORT`、`DB_NAME`、`DB_USER`、`DB_PASSWORD`

- **Redis**　使用与目标实例匹配的口令。

  `REDIS_HOST`、`REDIS_PORT`、`REDIS_PASSWORD`、`REDIS_DB`

- **Agent**　本地独立进程默认监听 8010，Compose 映射到宿主机 8011。

  `CANONICAL_AGENT_SERVICE_URL`

先确认目标是已创建的开发数据库。在 `backend/` 下检查并应用迁移，然后启动服务。

```bash
uv run --locked python manage.py check
uv run --locked python manage.py migrate --plan
uv run --locked python manage.py migrate
uv run --locked python manage.py runserver 127.0.0.1:8000
```

通过 [健康检查](http://127.0.0.1:8000/health) 确认服务响应。迁移只负责建立表结构；项目资料需通过管理后台或自行准备的数据导入。

## 测试

以下命令适用于 Bash，在 `backend/` 下执行。临时环境变量只供本次测试使用。测试配置使用 SQLite 内存库，测试通过后仍需单独验证真实 MySQL、Redis 与外部服务的连接。

```bash
DJANGO_SECRET_KEY=ci-test-secret-key \
  BAIDU_MAP_AK=ci-test-baidu-ak \
  ALLOWED_HOSTS=localhost,127.0.0.1 \
  uv run --locked python manage.py test tests \
  --settings=heritage_project.test_settings
```

测试目录涵盖管理权限、内容展示、用户创作、会话校验及代理行为。调试单个场景时，可将测试标签替换为 `tests.test_agent_auth_verify` 等模块路径。

### 跨服务测试

会话与事件流测试要在同一个 Python 进程内导入 Django 与 Agent，默认跳过。请使用同时具备两套依赖的隔离环境，沿用上面的测试配置，单独运行：

```bash
DJANGO_SECRET_KEY=ci-test-secret-key \
  BAIDU_MAP_AK=ci-test-baidu-ak \
  ALLOWED_HOSTS=localhost,127.0.0.1 \
  CANONICAL_STACK_TESTS=1 \
  python manage.py test \
  tests.test_canonical_stack_http \
  --settings=heritage_project.test_settings
```

该测试验证 Django 会话、CSRF 校验与 Agent HTTP/SSE 的协作，不覆盖 Nginx、真实浏览器或外部模型。
