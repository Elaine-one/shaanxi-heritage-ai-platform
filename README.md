# 陕西非物质文化遗产展示平台

陕西非遗主题的 Web 与 AI 应用，包含非遗名录、文化地图、资讯与政策、论坛与创作、个人中心和管理后台，以及基于 Agent 的非遗知识问答与智能旅行规划。项目用于个人学习和作品展示。

## 项目预览

![平台首页，展示安塞腰鼓、宝鸡社火脸谱和𰻝𰻝麺等非遗项目卡片](docs/assets/screenshots/home.jpg)

更多页面说明见[功能与界面导览](docs/features.md)。

## 主要功能

| 模块 | 主要能力 |
| --- | --- |
| 非遗名录 | 按级别、类别和地区筛选项目，查看历史渊源、技艺特色、文化价值与保护传承资料 |
| 非遗地图 | 在地图上浏览项目分布，通过点位与筛选列表查看项目详情 |
| 资讯与政策 | 浏览非遗动态、保护政策与法规文件 |
| 论坛与创作 | 发布主题与评论、关注用户、发布作品，在创作中心管理个人内容 |
| 个人中心 | 管理个人资料、收藏和浏览记录，提供简版智能规划对话；保存的旅行计划与攻略在完整工作台查看 |
| 智能助手 | 站点非遗知识问答、旅行规划、多轮修改与 HTML 攻略交付 |
| 管理后台 | 非遗项目、资讯、政策、论坛、创作与用户管理，以及操作记录 |

### 智能助手的两种入口

| | 非遗知识问答 | 智能规划 |
| --- | --- | --- |
| 入口 | 首页、名录、项目详情、地图、资讯、政策、论坛、创作中心与个人中心等页面右下角的悬浮助手 | 登录后进入「个人中心 → 智能规划」，或点击右上角 ↗ 打开完整工作台 |
| 用途 | 查询技艺、传承与地域资料，继续追问并查看出处 | 结合日期、交通、预算与兴趣安排路线，修改行程并保存攻略 |
| 状态 | 当前页面保留最近几轮问答，匿名可用 | 简版对话与完整工作台共用服务端会话，可回看并继续 |
| 实现 | [悬浮助手](frontend/js/components/knowledge-assistant.js) | [个人中心](frontend/js/pages/user/compact-planning.js) · [完整工作台](frontend/pages/agent-workbench.html) |

例如，在名录中读到华阴老腔，可以直接询问它和当地皮影戏的关系；如果接下来想安排一天去华阴，进入智能规划并提供出行日期和返程时间。名录资料能说明项目背景，具体演出与体验仍需按日期核实。

## 技术栈

| 层次 | 技术 |
| --- | --- |
| 访客网站 | 原生 HTML、CSS、JavaScript（多页应用，无构建链） |
| 管理后台 | Vue 3、Vite、Pinia、Element Plus |
| 业务服务 | Python 3.11、Django 4.2、Django REST Framework、MySQL、Redis |
| 智能助手 | Python 3.11、FastAPI、LangChain、LangGraph、MySQL、ChromaDB、Neo4j、MinIO、SQLite |
| 交付与运行 | uv、npm、Docker Compose、Nginx（HTTPS） |

## 系统架构

下图对应仓库提供的 [Docker Compose 部署](docker/compose.yaml)。浏览器通过同一个 HTTPS 站点访问两套前端；Nginx 提供静态文件，把业务接口交给 Django，把问答与规划接口交给 FastAPI。两套服务共用 Django 身份体系，各自管理数据。

```mermaid
flowchart TB
    accTitle: 陕西非物质文化遗产展示平台部署架构
    accDescr: Nginx 提供访客网站与管理端静态文件，将 /api/、/api/admin/ 与 /health 转发给 Django，将 /api/v1/ 转发给 FastAPI。Django 使用业务 MySQL 与 Redis，并为 Agent 提供会话校验与收藏接口；Agent 使用独立 MySQL 库、Chroma、Neo4j、SQLite 与 MinIO。
    subgraph clients["浏览器"]
        site["访客网站<br/>名录 · 地图 · 资讯 · 论坛 · 创作 · 悬浮助手"]
        admin["管理后台<br/>/vue-admin/"]
    end
    site --> gw
    admin --> gw
    gw["Nginx · HTTPS<br/>静态文件 · API 转发 · SSE 透传"]
    gw -->|/api/ · /api/admin/ · /health| web["Django REST Framework<br/>业务接口 · 身份 · 管理 API · 社区审核"]
    gw -->|/api/v1/| api["FastAPI · Agent<br/>站点问答 · 规划运行时"]
    web --> biz[("MySQL · heritage_db<br/>项目 · 用户 · 社区")]
    web --> redis[("Redis<br/>验证码 · 缓存 · 限流")]
    api -->|会话校验 · 收藏桥| web
    api --> agentdb[("MySQL · heritage_agent_v1<br/>会话 · Run · 计划 · 报告元数据")]
    api --> knowledge[("Chroma · Neo4j<br/>已发布语料 · 知识图谱")]
    api --> state[("SQLite<br/>执行检查点 · 用户记忆")]
    api --> minio[("MinIO<br/>报告 HTML")]
    api --> external["外部服务<br/>模型 · 地图 · 路线 · 天气 · 网页"]
```

反向代理、身份校验流程、数据归属与接口入口说明见[平台架构与部署](docs/architecture.md)；Agent 内部分层见 [Agent 架构总览](Agent/docs/architecture/overview.md)。

## 目录结构

```text
.
├── Agent/               # FastAPI 服务：站点问答、规划运行时、知识检索与报告交付
│   ├── docs/            # Agent 架构与功能文档（architecture/、features/）
│   ├── skills/          # 运行时技能（SKILL.md 与参考资料）
│   └── tests/           # 单元、API、契约、集成与验收资料
├── backend/             # Django 业务服务、身份与管理 API
├── frontend/            # 访客网站多页前端（原生 HTML/CSS/JS）
├── admin-frontend/      # Vue 3 管理后台
├── docker/              # Compose 叠加配置、Dockerfile 与 Nginx 路由
├── docs/                # 跨模块架构、功能导览、工程指南与截图资源
├── scripts/             # 本地维护与诊断脚本
└── .github/             # CI 工作流与部署模板检查
```

## 快速开始

本地运行需要 Docker Compose、Bash 和 OpenSSL。构建管理后台还需 Node.js 22 与 npm。以下步骤在仓库根目录执行（Windows 下使用 Git Bash）。

### 1. 准备配置

```bash
cp -n .env.example .env
cp -n backend/.env.example backend/.env
cp -n Agent/.env.example Agent/.env
```

| 配置模板 | 配置内容 |
| --- | --- |
| [根目录](.env.example) | MySQL、Redis、Neo4j、MinIO 的账号与口令，知识检索依赖开关 |
| [业务服务](backend/.env.example) | Django 签名密钥、站点域名、地图与邮件服务 |
| [Agent 服务](Agent/.env.example) | 模型接口、地图与天气服务、知识检索配置 |

启动前请设置独立的服务口令和 Django 签名密钥。Django 要求 `BAIDU_MAP_AK` 非空，地图展示还需有效密钥与匹配的域名配置；对话功能需要可用的模型接口。已有配置文件不会被上述命令覆盖。

### 2. 构建管理后台并启动开发环境

```bash
(cd admin-frontend && npm ci && npm run build)
bash scripts/generate-local-cert.sh
docker compose --project-directory . -f docker/compose.yaml -f docker/compose.dev.yaml config --quiet
# 首次准备或依赖变更时构建，复用本机缓存；日常启动跳过此步
docker compose --project-directory . -f docker/compose.yaml -f docker/compose.dev.yaml build agent backend
docker compose --project-directory . -f docker/compose.yaml -f docker/compose.dev.yaml up -d
```

服务就绪后，打开 [访客网站](https://localhost/) 或 [管理后台](https://localhost/vue-admin/)。本地 HTTPS 使用自签证书；管理后台需要具备管理权限的账号。

开发环境复用已构建镜像并挂载源码，修改代码无需重建 Agent 镜像。部署环境（全部使用镜像、不挂载源码）的构建与启动见 [Docker 环境说明](docker/README.md)。

首次启动会初始化数据库结构，项目名录、业务内容和管理账号需另行准备，仓库不提供业务数据库或知识库数据。启用本地知识检索还需准备[嵌入模型与语料索引](Agent/data/README.md)。

## 项目文档

| 主题 | 文档 |
| --- | --- |
| 平台架构与部署 | [平台架构与部署](docs/architecture.md) |
| 功能与界面导览 | [功能与界面导览](docs/features.md) |
| 开发、数据维护与验证 | [工程指南](docs/engineering.md) |
| 访客网站 | [frontend/README.md](frontend/README.md) · [测试说明](frontend/tests/README.md) |
| 业务服务 | [backend/README.md](backend/README.md) |
| 管理后台 | [admin-frontend/README.md](admin-frontend/README.md) |
| 智能助手 | [Agent/README.md](Agent/README.md) · [Agent 架构](Agent/docs/architecture/overview.md) · [智能规划](Agent/docs/features/planning.md) · [知识能力](Agent/docs/features/knowledge.md) · [Agent 测试](Agent/tests/README.md) · [技能说明](Agent/skills/README.md) |
| Docker 运行环境 | [docker/README.md](docker/README.md) |
| 持续集成 | [.github/workflows/ci.yml](.github/workflows/ci.yml) |

## 授权声明

© Elaine-one。项目用于作品展示，欢迎浏览学习。部署、修改、分发及其他使用方式的授权范围与例外见 [LICENSE](LICENSE)。第三方内容适用各自的许可条款。
