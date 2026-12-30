# 陕西非物质文化遗产展示平台

从一张地图认识陕西非遗，沿着感兴趣的项目规划一次旅行。平台把非遗名录、文化地图、资讯政策、社区创作与智能助手连接起来，为访客提供浏览、问答和行程规划服务，也为管理人员提供内容维护与审核后台。

[功能导览](docs/features.md) · [系统架构](docs/architecture.md) · [快速开始](#快速开始) · [开发指南](docs/engineering.md)

![平台首页展示华阴老腔、西安鼓乐、蔡伦造纸传说和右下角的非遗小助手](docs/assets/screenshots/home.jpg)

[截图与图片来源](docs/features.md#截图与图片来源)

## 主要功能

- **名录与地图**　按地区、类别和级别筛选项目，在地图上展开同一项目的多地分布，查看技艺特色、历史渊源与传承资料。
- **资讯与政策**　按分类和关键词查找非遗动态、保护政策与法规。
- **社区与创作**　发布作品、参与论坛讨论、关注用户，在个人中心管理收藏和浏览记录。
- **内容管理**　维护项目档案与资讯，审核作品、处理举报，管理账号并查看操作记录。

### 从了解非遗到安排行程

凤翔泥塑的虎头挂片是怎么做出来的？在名录里点开右下角的小老虎，访客无需登录就能提问。点击[回答中的引用编号](docs/features.md#追问与查看出处)可以核对原文，也可以从项目卡片进入档案。

想去宝鸡看泥塑，可以登录后进入 **个人中心 → 智能规划**，说明出发日期、交通方式和返程时间。切换到完整工作台，对照时间线调整行程，查看已保存的版本，下载 HTML 攻略或打印为 PDF。具体场馆的开放时间和体验名额仍需在出发前核实。

## 系统架构

![系统总体架构图](docs/assets/diagrams/architecture/platform.svg)

Nginx 为访客网站和管理后台提供统一入口。Django 管理用户、非遗档案和社区内容。FastAPI 提供问答与旅行规划，旅行规划通过 Django 校验用户身份。

Django 导出公开目录快照，供混合检索索引和知识图谱分别发布。站点问答从公开语料中检索证据。规划助手按需查询项目关系、地点和路线，程序核对行程约束与保存结果。Agent 用 MySQL 保存对话、偏好、行程修订和攻略版本，用 SQLite 保存执行检查点与回执，完整的 HTML 攻略存入 MinIO。

### 技术栈

| 模块 | 核心技术 |
| --- | --- |
| [访客网站](frontend/README.md) | HTML、CSS、原生 JavaScript |
| [管理后台](admin-frontend/README.md) | Vue 3、Vite、Pinia、Element Plus |
| [业务服务](backend/README.md) | Django、Django REST Framework、MySQL、Redis |
| [智能助手](Agent/README.md) | FastAPI、LangChain、LangGraph、Chroma、Neo4j、MySQL、SQLite、MinIO |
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

**首次运行**　源码不含演示数据和账号。空库启动后可以查看页面和登录入口。已有环境请先阅读[旧库升级与挂载目录说明](docker/README.md#数据目录与初始化)，从备份恢复请走[整站恢复流程](docker/README.md#整站备份与恢复)。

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

上述命令会保留已有配置。启动前请设置独立的服务口令、Django 签名密钥，并填写可用的模型地址、密钥和模型 ID。

两处地图功能分别配置，可按需启用。

- **文化地图**　在 `backend/.env` 中填写与域名匹配的浏览器端 `BAIDU_MAP_AK`。留空时仍可浏览项目列表和详情，地图区域提示暂不可用。
- **旅行规划**　在 `Agent/.env` 中取消 `AGENT_DEV_TRAVEL_PROVIDER_FACTORY` 的注释，填写 `AMAP_API_KEY`，启用内置的地点、路线和天气查询。

### 2. 构建管理后台并生成本地证书

```bash
(cd admin-frontend && npm ci &&
  npm run build)
bash scripts/generate-local-cert.sh
```

### 3. 启动开发环境

首次启动先保留 `Agent/.env` 中三项本地语料配置的注释。`INSTALL_KNOWLEDGE` 只控制是否安装检索依赖。下面依次检查配置、构建镜像并启动服务。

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

日常启动只需执行以 `up -d` 结尾的命令。服务就绪后访问[访客网站](https://localhost/)或[管理后台](https://localhost/vue-admin/)。本地 HTTPS 使用自签证书，管理后台需要[管理账号](backend/README.md#管理账号)。

如有授权的业务资料，先[导入目录和媒体](docs/data-design.md#目录导入与恢复)。要让小助手引用这些资料，还需准备嵌入模型、导出公开快照并[发布知识索引](Agent/docs/features/knowledge.md#语料维护与发布)。更新后台内容后，已发布的知识不会自动刷新。

## 深入阅读

- [部署拓扑与身份校验](docs/architecture.md)介绍请求如何在网关、业务服务和智能助手之间流转。
- [知识检索与发布](Agent/docs/features/knowledge.md)介绍资料来源、引用与图谱查询。
- [行程与攻略版本](Agent/docs/features/planning.md)介绍需求确认、路线校验和攻略交付。
- [开发与验证](docs/engineering.md)汇总联调端口、自动检查和常见故障。

## License

Copyright © 2025–2026 Elaine-one. All rights reserved.

详见 [LICENSE](LICENSE)。
