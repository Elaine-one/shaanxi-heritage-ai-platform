# 陕西非物质文化遗产展示平台

从一张地图认识陕西非遗，沿着感兴趣的项目规划一次旅行。平台把非遗名录、文化地图、资讯政策、社区创作与智能助手连接起来，为访客提供浏览、问答和行程规划服务，也为管理人员提供内容维护与审核后台。

[功能导览](docs/features.md) · [系统架构](docs/architecture.md) · [快速开始](#快速开始) · [开发指南](docs/engineering.md)

![平台首页，展示安塞腰鼓、宝鸡社火脸谱和𰻝𰻝麺等非遗项目卡片](docs/assets/screenshots/home.jpg)

## 主要功能

- **名录与地图**　按地区、类别和级别筛选项目，在地图上比较分布，查看技艺特色、历史渊源与传承资料。
- **资讯与政策**　按分类和关键词查找非遗动态、保护政策与法规。
- **社区与创作**　发布作品、参与论坛讨论、关注用户，在个人中心管理收藏和浏览记录。
- **内容管理**　维护项目档案与资讯，审核作品、处理举报，管理账号并查看操作记录。

### 从了解非遗到安排行程

在名录里看到华阴老腔，想知道它和当地皮影戏的关系，可以直接打开页面右下角的**悬浮问答**，查看回答和引用出处。访客无需登录。

如果打算去华阴，登录后进入 **个人中心 → 智能规划**，说明出发日期、交通方式和返程时间。打开完整工作台，可以对照时间线调整行程、查看已保存的计划，也可以下载 HTML 攻略或通过打印保存为 PDF。两种规划界面共用会话。具体演出和预约条件仍需按出行日期核实。

## 系统架构

![系统总体架构图](docs/assets/diagrams/architecture/platform.svg)

Nginx 为访客网站和管理后台提供统一入口。Django 管理用户、非遗档案和社区内容。FastAPI 提供问答与旅行规划，通过 Django 校验用户身份，独立保存对话、行程修订和攻略版本。

后台维护的项目资料经独立流程发布到检索索引和知识图谱。问答引用已发布的公开资料，规划助手可以进一步查询地点与路线。完整攻略以 HTML 保存在 MinIO，MySQL 记录版本和可编辑内容。

### 技术栈

| 模块 | 核心技术 |
| --- | --- |
| [访客网站](frontend/README.md) | HTML、CSS、原生 JavaScript |
| [管理后台](admin-frontend/README.md) | Vue 3、Vite、Pinia、Element Plus |
| [业务服务](backend/README.md) | Django、Django REST Framework、MySQL、Redis |
| [智能助手](Agent/README.md) | FastAPI、LangChain、LangGraph、Chroma、Neo4j、SQLite、MinIO |
| [运行环境](docker/README.md) | Docker Compose、Nginx、Python 3.11、Node.js 22 |

## 目录结构

```text
.
├── frontend/       # 访客网站与测试
├── admin-frontend/ # 管理后台与测试
├── backend/        # 业务接口与权限
├── Agent/          # 问答与旅行规划
├── docker/         # 部署与网关配置
├── scripts/        # 本地维护工具
├── docs/           # 功能与架构指南
└── .github/        # 持续集成
```

## 快速开始

以下步骤适用于获授权的本地开发环境。准备 Docker Compose、Node.js 22、npm、Bash 和 OpenSSL，在仓库根目录执行命令。Windows 可以使用 Git Bash。

**数据准备**　首次启动会创建数据库表结构。示例截图中的业务数据、管理账号、嵌入模型与知识索引需另行准备。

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

启动前请设置独立的服务口令和 Django 签名密钥。百度在线底图需要配置与当前域名匹配的浏览器端 `BAIDU_MAP_AK`，留空时仍可浏览项目列表和详情，地图区域提示暂不可用。启动 Agent 需要有效的模型配置。已有配置文件不会被上述命令覆盖。

### 2. 构建管理后台并生成本地证书

```bash
(cd admin-frontend && npm ci &&
  npm run build)
bash scripts/generate-local-cert.sh
```

### 3. 启动开发环境

以下构建命令用于首次准备镜像。启用本地检索时，启动 Agent 前需先完成[知识发布](Agent/docs/features/knowledge.md#语料维护与发布)。

```bash
docker compose --project-directory . \
  -f docker/compose.yaml \
  -f docker/compose.dev.yaml \
  config --quiet
docker compose --project-directory . \
  -f docker/compose.yaml \
  -f docker/compose.dev.yaml \
  build agent backend

docker compose --project-directory . \
  -f docker/compose.yaml \
  -f docker/compose.dev.yaml \
  up -d
```

日常启动只需执行以 `up -d` 结尾的命令。服务就绪后访问[访客网站](https://localhost/)或[管理后台](https://localhost/vue-admin/)。本地 HTTPS 使用自签证书，管理后台需要具备管理权限的账号。

## 深入阅读

- [部署拓扑与身份校验](docs/architecture.md)介绍请求如何在网关、业务服务和智能助手之间流转。
- [知识检索与发布](Agent/docs/features/knowledge.md)介绍资料来源、引用与图谱查询。
- [行程与攻略版本](Agent/docs/features/planning.md)介绍需求确认、路线校验和攻略交付。
- [开发与验证](docs/engineering.md)汇总联调端口、自动检查和常见故障。

## License

Copyright © 2025–2026 Elaine-one. All rights reserved.

详见 [LICENSE](LICENSE)。
