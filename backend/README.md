# Django 业务服务

Django 和 Django REST Framework 为访客网站与管理后台提供业务接口。两套前端共用账号、项目档案和内容审核状态。旅行规划服务通过 Django 校验身份和读取获准访问的收藏，独立保存对话与行程。

## 业务数据关系

非遗项目可以同名。收藏、浏览历史和用户创作通过项目主键关联，名录级别、批次和申报信息由认定记录描述。读取项目详情和记录登录用户的浏览历史是两次请求，同一用户再次浏览同一项目时更新访问时间。

![核心业务数据库实体关系图](../docs/assets/diagrams/data/business-entities.svg)

图中展示用户与内容的主要关系。项目与认定、人物、场所及图片的关联见[业务目录与数据关系](../docs/data-design.md)。

## 接口分组

| 路径 | 功能 |
| --- | --- |
| `/api/items/`、`/api/map/config/` | 名录、首页推荐、文化分布点与地图配置 |
| `/api/news/`、`/api/policies/` | 资讯与政策 |
| `/api/favorites/`、`/api/history/` | 项目收藏与浏览历史 |
| `/api/auth/` | 注册、登录、退出、验证码与密码重置 |
| `/api/profile/` | 查看与编辑个人资料、更换或清除头像 |
| `/api/forum/` | 帖子、评论与社区互动 |
| `/api/creations/` | 作品发布、编辑和浏览 |
| `/api/admin/` | 内容维护、社区治理、账号管理与操作记录 |
| `/api/agent-auth/` | 校验规划会话身份、提供用户收藏 |
| `/api/media/auth/` | 供 Nginx 检查媒体访问权限，仅返回判定结果 |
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

用户上传与目录资源分区存放在 `media/`。`admin_static/` 由管理后台构建生成。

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

先确认目标是已创建的开发数据库。在 `backend/` 下检查配置和待执行的迁移。

```bash
uv run --locked python manage.py check
uv run --locked python manage.py migrate --plan
```

若待执行迁移包含 [0021_catalog](heritage_api/migrations/0021_catalog.py)，请先检查旧库。项目、资讯、政策任一表已有记录时，这项迁移会中止。请保留旧库和媒体备份，在独立新库核对数据转换和关联关系。不要清空旧表或跳过迁移检查。

确认目标为新库或已完成目录迁移的开发库后，执行以下命令。

```bash
uv run --locked python manage.py migrate
uv run --locked python manage.py runserver 127.0.0.1:8000
```

通过[健康检查](http://127.0.0.1:8000/health)确认服务响应。新库不含演示数据。如有授权业务包，请先完成[目录导入与恢复](../docs/data-design.md#目录导入与恢复)中的导入步骤，再在后台编辑。后台修订会影响后续整包导入。

## 管理账号

在已完成迁移的新环境中，若尚无管理员，可用 Django 交互命令创建首个超级用户。请先核对目标数据库，以下两种方式任选其一。

- 独立开发时在 `backend/` 下执行 `uv run --locked python manage.py createsuperuser`。
- 使用 Compose 开发环境时，在仓库根目录对已运行的后端执行以下命令。

```bash
docker compose --project-directory . \
  -f docker/compose.yaml -f docker/compose.dev.yaml \
  exec backend python manage.py createsuperuser
```

按提示输入凭据后，通过已构建或由 Vite 提供的 `/vue-admin/` 登录。日常维护可由超级用户在用户详情中为其他账号选择「设为管理员」（`is_staff`）。

## 测试

以下命令适用于 Bash，在 `backend/` 下执行。临时环境变量只供本次测试使用。测试配置使用 SQLite 内存库，测试通过后仍需单独验证真实 MySQL、Redis 与外部服务的连接。

```bash
DJANGO_SECRET_KEY=ci-test-secret-key \
  BAIDU_MAP_AK=ci-test-baidu-ak \
  ALLOWED_HOSTS=localhost,127.0.0.1 \
  uv run --locked python manage.py test tests \
  --settings=heritage_project.test_settings
```

调试单个场景时，可将命令中的 `tests` 替换为模块路径。目录筛选与媒体访问见 `tests.test_catalog_contract`，后台修订与首页推荐见 `tests.test_catalog_admin`，目录备份与恢复见 `tests.test_catalog_backup`，跨服务身份校验见 `tests.test_agent_auth_verify`。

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
