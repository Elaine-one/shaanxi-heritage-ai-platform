# 🖥️ Django 后端服务

<div align="center">

![Python](https://img.shields.io/badge/Python-3.8+-blue.svg)
![Django](https://img.shields.io/badge/Django-4.2-green.svg)
![Django REST Framework](https://img.shields.io/badge/DRF-3.14-orange.svg)
![License](https://img.shields.io/badge/License-CC%20BY--NC--SA%204.0-red.svg)

</div>

---

## 📖 项目概述

陕西非遗文化智能旅游平台的后端服务，提供用户认证、非遗数据管理与论坛系统。新版 Agent 统一走 canonical `/api/v1/`，不再由 Django 代理旧 Agent。

基于 **Django 4.2** + **Django REST Framework** 构建的后端 API 服务，为前端提供数据接口和业务逻辑支持。

---

## ✨ 核心功能

| 功能 | 说明 |
|:---|:---|
| 🔐 **用户认证** | 邮箱注册、登录、密码重置、验证码 |
| 🏛️ **非遗管理** | 非遗项目 CRUD、收藏、浏览历史 |
| 🗺️ **地图服务** | 百度地图 API 配置、地理编码 |
| 💬 **论坛系统** | 帖子、评论、点赞、收藏、标签 |
| 🎨 **创作中心** | 用户创作内容管理 |
| 📰 **资讯政策** | 新闻资讯、政策法规展示 |
| 🤖 **Agent 代理** | 反向代理 AI 规划服务（生产环境由 Nginx 直连） |

---

## 🏗️ 技术架构

### 技术栈

| 类别 | 技术 |
|:---|:---|
| **框架** | Django 4.2 + DRF 3.14 |
| **数据库** | MySQL 8.0 |
| **缓存** | Redis |
| **跨域处理** | django-cors-headers |
| **HTTP 客户端** | httpx (Agent 代理) |

---

## 📂 项目结构

```
backend/
├── heritage_project/           # ⚙️ Django项目配置
│   ├── settings.py            # 开发环境配置
│   ├── settings_production.py # 生产环境配置
│   ├── urls.py                # 主路由配置
│   ├── middleware.py          # 自定义中间件
│   ├── wsgi.py                # WSGI入口
│   └── asgi.py                # ASGI入口
│
├── heritage_api/               # 📦 核心应用
│   ├── api/                   # 🔌 API视图层
│   │   ├── auth.py           # 认证接口
│   │   ├── heritage.py       # 非遗接口
│   │   ├── user.py           # 用户接口
│   │   ├── history.py        # 历史记录接口
│   │   ├── forum.py          # 论坛接口
│   │   ├── map.py            # 地图接口
│   │   ├── agent.py          # Agent代理接口
│   │   └── admin_api.py      # 管理后台接口
│   │
│   ├── serializers/          # 📋 序列化器
│   │   ├── heritage.py
│   │   ├── user.py
│   │   └── forum.py
│   │
│   ├── services/             # 🔧 业务服务
│   │   └── search.py         # 搜索服务
│   │
│   ├── models.py             # 💾 核心数据模型
│   ├── user_models.py        # 用户相关模型
│   ├── forum_models.py       # 论坛相关模型
│   ├── creation_models.py    # 创作中心模型
│   ├── urls.py               # API路由
│   ├── forum_urls.py         # 论坛路由
│   ├── redis_utils.py        # Redis工具
│   ├── date_utils.py         # 日期工具
│   ├── map_config.py         # 地图配置
│   └── utils.py              # 通用工具
│
├── static/                    # 📁 静态文件
├── .env.example               # 环境变量示例
├── requirements.txt           # Python依赖
├── manage.py                  # Django管理脚本
└── README.md                 # 项目文档
```

---

## 🚀 快速开始

### 环境要求

| 组件 | 版本 | 用途 |
|:---|:---|:---|
| Python | 3.11+ | 后端运行环境（uv 管理依赖） |
| MySQL | 8.0+ | 数据存储 |
| Redis | 6.0+ | 缓存与会话 |

### 安装部署

```bash
# 1. 安装依赖（uv；也可用仓库根目录的 docker compose 直接起整套）
uv sync

# 2. 配置环境变量（只需凭据；连接位置与默认值内置）
cp .env.example .env
```

### 数据库初始化

```bash
# 创建数据库迁移
python manage.py makemigrations

# 执行迁移
python manage.py migrate

# 导入非遗数据
python manage.py import_heritage_data
```

### 启动服务

```bash
# 开发环境
python manage.py runserver 0.0.0.0:8000

# 生产环境 (使用 gunicorn)
gunicorn heritage_project.wsgi:application --bind 0.0.0.0:8000
```

---

## 📡 API 文档

### 认证接口

| 接口 | 方法 | 描述 |
|:---|:---:|:---|
| `/api/auth/register/` | POST | 用户注册（邮箱注册） |
| `/api/auth/login/` | POST | 用户登录（邮箱登录） |
| `/api/auth/logout/` | POST | 用户登出 |
| `/api/auth/user/` | GET | 获取当前用户信息 |
| `/api/auth/csrf/` | GET | 获取 CSRF Token |
| `/api/auth/captcha/generate/` | GET | 生成图形验证码 |
| `/api/auth/captcha/verify/` | POST | 验证验证码 |
| `/api/auth/request-password-reset/` | POST | 请求密码重置 |
| `/api/auth/reset-password/` | POST | 重置密码 |
| `/api/auth/security-status/` | GET | 获取安全状态 |

### 非遗接口

| 接口 | 方法 | 描述 |
|:---|:---:|:---|
| `/api/items/` | GET | 获取非遗列表（支持分页、筛选、搜索） |
| `/api/items/{id}/` | GET | 获取非遗详情 |
| `/api/items/categories/` | GET | 获取所有类别列表 |
| `/api/items/regions/` | GET | 获取所有地区列表 |
| `/api/items/levels/` | GET | 获取所有级别列表 |

### 收藏 & 历史接口

| 接口 | 方法 | 描述 |
|:---|:---:|:---|
| `/api/favorites/` | GET | 获取用户收藏列表 |
| `/api/favorites/add/` | POST | 添加收藏 |
| `/api/favorites/remove/` | POST | 移除收藏 |
| `/api/favorites/check/` | GET | 检查收藏状态 |
| `/api/history/` | GET | 获取浏览历史列表 |
| `/api/history/add/` | POST | 添加浏览记录 |
| `/api/history/clear/` | DELETE | 清除所有浏览历史 |

### 用户接口

| 接口 | 方法 | 描述 |
|:---|:---:|:---|
| `/api/profile/` | GET/PATCH | 用户资料 |
| `/api/profile/me/` | GET | 获取当前用户详细信息 |
| `/api/profile/upload-avatar/` | POST | 上传用户头像 |
| `/api/analytics/` | GET | 获取用户创作分析数据 |
| `/api/export-data/` | POST | 导出用户数据 |
| `/api/user/stats/` | GET | 获取用户统计数据 |

### 资讯政策接口

| 接口 | 方法 | 描述 |
|:---|:---:|:---|
| `/api/news/` | GET | 新闻列表 |
| `/api/news/{id}/` | GET | 新闻详情 |
| `/api/policies/` | GET | 政策列表 |
| `/api/policies/{id}/` | GET | 政策详情 |

### 创作中心接口

| 接口 | 方法 | 描述 |
|:---|:---:|:---|
| `/api/creations/` | GET/POST | 创作列表/创建创作 |
| `/api/creations/{id}/` | GET/PUT/DELETE | 创作详情/更新/删除 |
| `/api/creation-likes/` | GET/POST | 点赞列表/点赞创作 |
| `/api/creation-comments/` | GET/POST | 评论列表/发表评论 |

### 论坛接口

| 接口 | 方法 | 描述 |
|:---|:---:|:---|
| `/api/forum/posts/` | GET/POST | 帖子列表/创建帖子 |
| `/api/forum/posts/{id}/` | GET/PUT/DELETE | 帖子详情/更新/删除 |
| `/api/forum/posts/{id}/like/` | POST | 切换帖子点赞状态 |
| `/api/forum/posts/{id}/favorite/` | POST | 切换帖子收藏状态 |
| `/api/forum/tags/` | GET | 标签列表 |
| `/api/forum/users/{id}/follow/` | POST | 切换用户关注状态 |

### Agent 网关接口

| 接口 | 方法 | 描述 |
|:---|:---:|:---|
| `/api/v1/{path}` | GET/POST/PATCH | 转发到 canonical Agent；旧 `/api/agent/` 明确返回 404 |
| `/api/map/config/` | GET | 获取百度地图 API 配置 |

### 管理后台接口

| 接口 | 方法 | 描述 |
|:---|:---:|:---|
| `/api/admin/login/` | POST | 管理员登录 |
| `/api/admin/users/` | GET/POST | 用户列表 / 创建用户 |
| `/api/admin/users/{id}/` | GET/PUT/DELETE | 用户详情 / 更新 / 删除 |
| `/api/admin/users/{id}/reset-password/` | POST | 重置用户密码 |
| `/api/admin/stats/` | GET | 管理统计数据 |
| `/api/admin/operation-logs/` | GET | 操作日志列表 |
| `/api/admin/forum/posts/` | GET | 论坛帖子管理 |
| `/api/admin/forum/posts/{id}/` | GET/PUT/DELETE | 帖子详情 / 操作 |
| `/api/admin/forum/tags/` | GET/POST | 标签列表 / 创建 |
| `/api/admin/forum/tags/{id}/` | PUT/DELETE | 标签更新 / 删除 |
| `/api/admin/forum/announcements/` | GET/POST | 公告列表 / 创建 |
| `/api/admin/forum/announcements/{id}/` | PUT/DELETE | 公告更新 / 删除 |
| `/api/admin/forum/rules/` | GET/POST | 版规列表 / 创建 |
| `/api/admin/forum/rules/{id}/` | PUT/DELETE | 版规更新 / 删除 |
| `/api/admin/forum/reports/` | GET | 举报列表 |
| `/api/admin/forum/reports/{id}/` | PUT | 处理举报 |
| `/api/admin/creations/` | GET | 创作列表管理 |
| `/api/admin/creations/{id}/` | GET/PUT/DELETE | 创作详情 / 操作 |

---

## 💾 数据模型

### 核心模型

| 模型 | 说明 |
|:---|:---|
| `Heritage` | 非遗项目 |
| `UserFavorite` | 用户收藏 |
| `UserHistory` | 浏览历史 |
| `News` | 新闻资讯 |
| `Policy` | 政策法规 |
| `AdminOperationLog` | 管理操作日志 |

### 用户 & 创作模型

| 模型 | 说明 |
|:---|:---|
| `UserProfile` | 用户资料 |
| `UserCreation` | 用户创作 |
| `CreationLike` | 创作点赞 |
| `CreationComment` | 创作评论 |
| `CreationFavorite` | 创作收藏 |

### 论坛模型

| 模型 | 说明 |
|:---|:---|
| `ForumPost` | 论坛帖子 |
| `ForumComment` | 论坛评论 |
| `ForumTag` | 论坛标签 |
| `ForumPostLike` | 帖子点赞 |
| `ForumCommentLike` | 评论点赞 |
| `ForumPostFavorite` | 帖子收藏 |
| `ForumUserFollow` | 用户关注 |
| `ForumReport` | 帖子/评论举报 |
| `ForumAnnouncement` | 论坛公告 |
| `ForumRule` | 论坛版规 |
| `ForumUserStats` | 用户统计 |

---

## 🔧 高级配置

### Agent 服务代理

同源开发请求经 Django `/api/v1/` 转发到 `CANONICAL_AGENT_SERVICE_URL`（通常指向本机 8010）；Nginx 部署配置也将 `/api/v1/` 代理到 canonical 服务。旧 8001 服务和 `/api/agent/` 代理入口已退役，不应再启动或配置 `AGENT_SERVICE_URL`。

### Redis 缓存

Redis 工具类封装提供以下功能：

| 功能 | 方法 |
|:---|:---|
| 验证码缓存 | `set_captcha()`, `get_captcha()` |
| 频率限制 | `check_rate_limit()` |
| 登录安全 | `incr_login_attempts()`, `is_login_locked()` |
| 浏览量工具（新闻、政策不使用） | `incr_view_count()`, `get_view_count()` |

### 新闻与政策浏览量

新闻和政策详情的 GET 请求使用数据库 `F('view_count') + 1` 原子更新；列表、排序和详情返回同一个数据库字段，不再叠加 Redis 增量。列表、详情响应均设置 `Cache-Control: no-store`；HEAD、OPTIONS、列表刷新和筛选不计为阅读。

历史遗留的 Celery 配置、beat 调度与空壳任务已随无 worker 的部署形态一并移除（项目当前不使用异步任务队列）。若从旧版本升级且 Redis 中仍存在 `news:view_count:*` / `policy:view_count:*` 遗留键，部署前请先核对后清理。

2026-10-03 本机只读核对：Redis 可连接，上述两类遗留键均为空，没有执行业务数据迁移或清空。回归命令（在 `backend/` 中运行）：

```bash
python manage.py test heritage_api.tests --settings=heritage_project.test_settings
python manage.py makemigrations --check --dry-run --settings=heritage_project.test_settings
```

本机 Conda `langchain_v1`：51 项测试通过（含 6 项新闻/政策计数测试），迁移检查无变化。测试使用隔离 SQLite 和 Redis 替身，覆盖落库、Redis 不可用、列表不计数、旧实例不会覆盖其他增量、HEAD/OPTIONS、无效详情及旧任务退役；未执行真实 MySQL 并发压测或服务重启测试。

### 跨栈 canonical HTTP 测试（默认跳过）

`heritage_api.tests.test_canonical_stack_http.CanonicalHttpStackTests` 会在 Django 测试进程内导入 Agent 栈（langgraph/fastapi），需要**同时具备 Django 与 Agent 依赖**的环境；backend 默认虚拟环境只有 Django 依赖，直接运行会导入报错。该模块默认 skip，纯 Django 的 verify endpoint 测试仍保留在 `test_agent_auth_verify.py`，不含任何 Agent 导入。

仅在具备两套依赖的环境中显式开启（从 `backend/` 运行）：

```bash
CANONICAL_STACK_TESTS=1 ./.venv/Scripts/python.exe manage.py test \
  heritage_api.tests.test_canonical_stack_http --settings=heritage_project.test_settings
```

未设置开关时运行上述命令会显示 1 skipped；`test_agent_auth_verify` 无需开关，始终运行 19 项纯 Django 测试。

---

## 🛠️ 开发指南

### 添加新的 API 接口

1. 在 `api/` 目录下创建视图
2. 在 `serializers/` 目录下创建序列化器
3. 在 `urls.py` 中注册路由

### 添加新的数据模型

1. 在 `models.py` 或单独的模型文件中定义
2. 创建迁移文件: `python manage.py makemigrations`
3. 执行迁移: `python manage.py migrate`

---

## 📄 版权声明

**© 2025 版权所有** - 本项目仅用于个人作品集展示，禁止任何形式的使用、修改、分发或商业利用。

---

## 📬 联系方式

- **项目维护者**: elaine
- **邮箱**: l2135772908@gmail.com
- **项目链接**: [GitHub Repository](https://github.com/Elaine-one/shaanxi-heritage-ai-platform)

---

<p align="center">
  <sub>Built with ❤️ for Shaanxi Intangible Cultural Heritage</sub>
</p>
