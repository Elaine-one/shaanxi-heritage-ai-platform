<h1 align="center">陕西非物质文化遗产展示平台</h1>

<p align="center">集非遗名录、文化地图、社区创作与智能旅行规划于一体的 Web 平台。</p>

<p align="center">
  <img src="https://img.shields.io/badge/Django-REST_Framework-245B48?style=flat-square" alt="Django REST Framework">
  <img src="https://img.shields.io/badge/Vue-3-398568?style=flat-square" alt="Vue 3">
  <img src="https://img.shields.io/badge/FastAPI-LangGraph-52677D?style=flat-square" alt="FastAPI · LangGraph">
  <img src="https://img.shields.io/badge/Docker-Compose-34669C?style=flat-square" alt="Docker Compose">
</p>

<p align="center">
  <a href="#功能">功能</a> ·
  <a href="#使用入口">使用入口</a> ·
  <a href="#系统架构">系统架构</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#项目文档">项目文档</a> ·
  <a href="docs/engineering.md">工程指南</a>
</p>

<p align="center">
  <img src="docs/assets/homepage.jpg" alt="平台首页，展示非遗名录、地图和社区导航，以及安塞腰鼓、宝鸡社火脸谱和面食技艺项目" width="100%">
</p>

平台以陕西非遗项目为核心，将项目档案、地理分布和公众创作联系起来。访客可以从名录中查找一项技艺，也可以从地图上了解一个地区的非遗；登录后可收藏项目、参与论坛、发表作品，或根据自己的兴趣规划旅行。管理人员通过独立后台维护平台内容和社区秩序。

## 功能

| 模块 | 主要功能 |
| --- | --- |
| 非遗名录 | 按地区、类别和级别筛选项目，查阅历史渊源、技艺特色、文化价值与保护传承资料 |
| 非遗地图 | 在地图上浏览项目分布，通过点位和列表查看项目详情 |
| 资讯与政策 | 浏览非遗动态、保护政策及相关公告 |
| 论坛与创作 | 发布主题、参与讨论、关注用户，在创作中心管理个人作品 |
| 个人中心 | 管理个人资料、收藏和浏览记录，查看已保存的旅行计划 |
| 智能助手 | 非遗知识问答、行程规划、多轮修改与 HTML 攻略交付 |
| 管理后台 | 用户与权限管理、名录维护、资讯与政策发布、作品审核、论坛举报处理和操作记录 |

## 使用入口

[访客网站](frontend/README.md)提供名录、地图、资讯、论坛和创作中心。[管理后台](admin-frontend/README.md)供管理人员维护同一批业务内容。网站内有两种使用智能助手的方式。

| | 非遗知识问答 | 智能规划 |
| --- | --- | --- |
| 从哪里进入 | 首页、名录、地图或项目详情页右下角的悬浮助手 | 登录后打开「个人中心 → 智能规划」，点击右上角 ↗ 进入完整工作台 |
| 适合做什么 | 查找技艺、传承与地域资料，继续追问并查看出处 | 结合日期、交通、预算和兴趣安排路线，修改行程并保存攻略 |
| 如何继续 | 当前页面保留最近几轮问答 | 简版对话和完整工作台共用服务端会话，可回看记录、继续规划 |
| 交互实现 | [悬浮助手](frontend/js/components/knowledge-assistant.js) | [个人中心](frontend/js/pages/user/compact-planning.js) · [完整工作台](frontend/pages/agent-workbench.html) |

例如，在名录中读到华阴老腔，可以直接问“它和当地皮影戏有什么关系？”。如果接下来想安排一天去华阴，进入智能规划，提供出行日期和返程时间。名录资料能说明项目背景，具体演出和体验仍需按日期核实。两个入口不会自动合并聊天记录。

## 系统架构

下图对应仓库提供的 [Docker Compose 部署](docker/compose.yaml)。浏览器通过同一个 HTTPS 站点访问两套前端。Django 负责平台业务与身份，FastAPI 负责问答和规划。箭头表示主要请求或数据访问方向。

```mermaid
flowchart TB
    accTitle: 陕西非物质文化遗产展示平台部署架构
    accDescr: Nginx 分发访客网站、管理后台和媒体文件，将业务接口交给 Django，将问答和规划交给 FastAPI。两套服务共用身份体系，独立管理数据。
    subgraph clients["用户界面"]
        site["访客网站<br/>名录 · 地图 · 论坛 · 创作"]
        ai["悬浮问答 · 智能规划<br/>个人中心与工作台"]
        admin["Vue 管理后台<br/>内容 · 用户 · 审核"]
    end
    site --> gw
    ai --> gw
    admin --> gw
    gw["Nginx · HTTPS<br/>静态资源 · API 转发 · SSE"]
    gw -->|/api/ 与 /api/admin/| web
    gw -->|/api/v1/| api
    gw --> files["站点与媒体文件<br/>前端 · 管理端构建产物 · 上传文件"]
    subgraph services["应用服务"]
        web["Django REST Framework<br/>业务接口 · 权限 · 操作日志"]
        api["FastAPI<br/>站点问答 · 规划运行时"]
        api -->|身份校验与授权收藏| web
    end
    web --> biz[("MySQL · 业务库<br/>项目 · 用户 · 社区")]
    web --> cache[("Redis<br/>缓存 · 验证码 · 限流")]
    api --> state[("MySQL · Agent 库<br/>会话 · 执行 · 报告")]
    api --> assets["知识与状态存储<br/>Chroma · Neo4j · SQLite"]
    api --> adapters["外部服务<br/>模型 · 搜索 · 地图 · 天气"]
    api -.-> archive[("MinIO<br/>报告文件存储")]
```

### 一项非遗资料如何到达用户

- **网站展示**。管理人员通过后台维护项目，Django 读取业务库并应用[字段核验规则](shared/fact_policy.py)。名录、地图和详情页通过业务 API 展示资料，图片由媒体路径提供。
- **知识查询**。维护人员将资料同步到语料索引和关系图。问答从已发布语料取证，规划可按需查询项目关系。编辑项目后，网站与检索结果可能暂时处于不同版本。
- **计划保存**。规划服务向 Django 校验登录会话，按用户保存工作稿和攻略版本。检查点用于恢复执行，报告元数据和结构化编辑内容由 Agent 库提供，MinIO 保存报告正文。

[Agent 分层与问答时序](Agent/README.md#服务架构) · [数据更新与验证](docs/engineering.md#数据更新) · [开发与部署拓扑](docs/engineering.md#运行环境)

## 快速开始

本地运行需要 Docker Compose、Bash 和 OpenSSL。构建管理后台还需 Node.js 22 与 npm。以下步骤适用于获得授权的本地环境，请在仓库根目录执行。

### 1. 准备配置

```bash
cp -n .env.example .env
cp -n backend/.env.example backend/.env
cp -n Agent/.env.example Agent/.env
```

| 配置模板 | 配置内容 |
| --- | --- |
| [根目录](.env.example) | MySQL、Redis、Neo4j、MinIO 的账号和口令，知识检索依赖开关 |
| [业务服务](backend/.env.example) | Django 签名密钥、站点域名、地图和邮件服务 |
| [Agent 服务](Agent/.env.example) | 模型接口、地图与天气服务、知识检索配置 |

启动前请设置独立的服务口令和 Django 签名密钥。Django 要求 `BAIDU_MAP_AK` 非空，地图展示还需有效的密钥和匹配的域名配置。对话功能需要可用的模型接口。已有配置文件不会被上述命令覆盖。

### 2. 构建管理后台并启动开发环境

```bash
(cd admin-frontend && npm ci && npm run build)
bash scripts/generate-local-cert.sh
docker compose --project-directory . -f docker/compose.yaml -f docker/compose.dev.yaml config --quiet
# 首次准备或依赖变更时构建，复用本机缓存；日常启动跳过此步
docker compose --project-directory . -f docker/compose.yaml -f docker/compose.dev.yaml build agent backend
docker compose --project-directory . -f docker/compose.yaml -f docker/compose.dev.yaml up -d
```

服务就绪后，打开 [访客网站](https://localhost/) 或 [管理后台](https://localhost/vue-admin/)。本地 HTTPS 使用自签名证书。管理后台需要具备相应权限的账号。

开发环境复用已构建镜像并挂载源码，改代码不需要重建 Agent 镜像。部署环境（全部使用镜像，不挂源码）的构建与启动方式见 [Docker 环境说明](docker/README.md)。

首次启动会初始化数据库结构。项目名录、业务内容和管理账号需要另行准备，仓库不提供业务数据库备份。启用本地知识检索还需准备[嵌入模型与语料索引](Agent/data/README.md)。

## 项目文档

| 目录 | 文档 | 主要技术 |
| --- | --- | --- |
| [`frontend/`](frontend/) | [访客网站](frontend/README.md) | HTML、CSS、JavaScript |
| [`backend/`](backend/) | [业务服务](backend/README.md) | Django、Django REST Framework、MySQL、Redis |
| [`admin-frontend/`](admin-frontend/) | [管理后台](admin-frontend/README.md) | Vue 3、Vite、Pinia、Element Plus |
| [`Agent/`](Agent/) | [智能助手与旅行规划](Agent/README.md) | FastAPI、LangGraph、Chroma、Neo4j |

[访客端测试](frontend/tests/README.md) · [后端测试](backend/README.md#测试) · [管理端测试](admin-frontend/README.md#测试与构建) · [Agent 测试](Agent/tests/README.md)

[Docker 环境说明](docker/README.md) · [Nginx 路由](docker/nginx/locations.conf) · [共享数据核验规则](shared/fact_policy.py) · [持续集成与测试](.github/workflows/ci.yml)

## 授权声明

© Elaine-one。项目用于作品展示，欢迎浏览学习。部署、修改、分发及其他使用方式的授权范围与例外见 [LICENSE](LICENSE)。第三方内容适用各自的许可条款。
