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
  <a href="#系统架构">系统架构</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#项目文档">项目文档</a>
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

## 系统架构

访客网站和管理后台共用 Django 业务服务。旅行 Agent 独立运行，沿用平台的登录身份。Nginx 提供统一的 HTTPS 入口，按请求路径分发静态资源、业务 API 和对话事件流。

```mermaid
flowchart TB
    accTitle: 陕西非物质文化遗产展示平台架构
    accDescr: 访客网站和管理后台通过 Nginx 访问 Django 业务服务。访客网站还可访问独立的 Agent 服务，Agent 向 Django 校验会话。
    site["访客网站 · JavaScript"] --> gateway["Nginx · HTTPS"]
    admin["管理后台 · Vue 3"] --> gateway
    gateway -->|业务 API| web["Django REST Framework"]
    gateway -->|对话 API · SSE| agent["FastAPI · LangGraph"]
    agent -->|会话校验| web
    web --> db[("MySQL")]
    web --> redis[("Redis")]
    agent --> db
    agent --> knowledge["语料检索与图谱查询"]
    agent --> tools["模型、地图与在线检索"]
    knowledge --> chroma[("Chroma")]
    knowledge --> neo[("Neo4j")]
```

- **业务数据**：Django 管理非遗项目、用户、社区和内容审核。MySQL 分库保存平台业务数据与 Agent 运行数据，Redis 用于缓存和访问频率控制。
- **身份与权限**：管理端使用 Vue Router 和 Pinia 管理登录状态，Django 在接口层校验操作权限。Agent 向 Django 核验用户会话，按用户隔离对话和计划。
- **知识与旅行服务**：本地语料检索和知识图谱提供非遗资料与项目关系。开放时间、场次、预约和交通等动态信息按出行需求查询。平台详情页保留完整项目档案，旅行攻略聚焦行程与现场体验。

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

### 2. 构建管理后台并启动服务

```bash
(cd admin-frontend && npm ci && npm run build)
bash scripts/generate-local-cert.sh
docker compose config --quiet
docker compose up --build
```

服务就绪后，打开 [访客网站](https://localhost/) 或 [管理后台](https://localhost/vue-admin/)。本地 HTTPS 使用自签名证书。管理后台需要具备相应权限的账号。

首次启动会初始化数据库结构。项目名录、业务内容和管理账号需要另行准备，仓库不提供业务数据库备份。启用本地知识检索还需准备[嵌入模型与语料索引](Agent/data/README.md)。

## 项目文档

| 目录 | 文档 | 主要技术 |
| --- | --- | --- |
| [`frontend/`](frontend/) | [访客网站](frontend/README.md) | HTML、CSS、JavaScript |
| [`backend/`](backend/) | [业务服务](backend/README.md) | Django、Django REST Framework、MySQL、Redis |
| [`admin-frontend/`](admin-frontend/) | [管理后台](admin-frontend/README.md) | Vue 3、Vite、Pinia、Element Plus |
| [`Agent/`](Agent/) | [智能助手与旅行规划](Agent/README.md) | FastAPI、LangGraph、Chroma、Neo4j |

[访客端测试](frontend/tests/README.md) · [后端测试](backend/README.md#测试) · [管理端测试](admin-frontend/README.md#测试与构建) · [Agent 测试](Agent/tests/README.md)

[部署配置](compose.yaml) · [Nginx 路由](docker/nginx/locations.conf) · [共享数据核验规则](shared/fact_policy.py) · [持续集成与测试](.github/workflows/ci.yml)

## 授权声明

© Elaine-one。项目用于作品展示，欢迎浏览学习。部署、修改、分发及其他使用方式的授权范围与例外见 [LICENSE](LICENSE)。第三方内容适用各自的许可条款。
