# 陕西非物质文化遗产智能旅游平台

<p align="center">
  <video src="https://github.com/user-attachments/assets/08d4fce6-b204-4947-839b-da6863727123" width="100%" autoplay loop muted playsinline></video>
</p>

<div align="center">

![Python](https://img.shields.io/badge/Python-3.11+-blue.svg)
![Django](https://img.shields.io/badge/Django-4.2-green.svg)
![FastAPI](https://img.shields.io/badge/FastAPI-0.134+-orange.svg)
![License](https://img.shields.io/badge/License-GPL--3.0-blue.svg)
![GitHub Stars](https://img.shields.io/github/stars/Elaine-one/shaanxi-heritage-ai-platform?style=social)
![GitHub Forks](https://img.shields.io/github/forks/Elaine-one/shaanxi-heritage-ai-platform?style=social)

</div>

***

## 📖 项目简介

基于 **AI 大语言模型** 与 **LangGraph 执行内核**，构建的陕西非物质文化遗产数字化展示与智能旅游规划平台。

### 🎯 核心价值

|      维度      | 价值              |
| :----------: | :-------------- |
| 🏛️ **文化传承** | 数字化保存与展示陕西非遗资源  |
|  🤖 **智能体验** | AI 驱动的个性化旅游规划服务 |
|  💬 **用户互动** | 社区化的文化交流与内容创作   |

***

## ✨ 功能特性

### 🏛️ 非遗文化展示

- 丰富的非遗项目数据库（名称、类别、级别、地区、批次、历史渊源、传承人等）
- 地图可视化地理分布（支持高德/百度地图切换）
- 非遗详情页与图库展示
- 非遗资讯与政策法规独立板块

### 🗺️ 智能旅游规划

- AI 驱动的个性化路线规划（基于真实道路距离优化，解决回头路问题）
- 基于天气、位置的非遗景点推荐（Open-Meteo 免费天气 API）
- 工作稿确认后生成可下载的 HTML 攻略（专业手册 / 旅行杂志两种版式）

### 🤖 AI 智能助手

- 基于 **LangGraph 执行内核**的可恢复对话：Run 持久化、SSE 流式增量、提问卡挂起/恢复、取消与终态通知
- 上下文管理：Transcript 全文保留，历史摘要与执行归档按需回读；思考通道由开关控制是否投影到前端
- 知识图谱检索（Neo4j）与 RAG 增强检索（已发布语料向量索引）
- MCP（Model Context Protocol）工具调用：高德地图、天气查询、周边搜索等
- 多厂商 LLM 切换（OpenAI / DashScope / DeepSeek / 智谱 GLM / Moonshot / Ollama），统一读取 `LLM_*` 配置

### 👥 社区互动

- 论坛系统：帖子、评论、标签、公告、规则、举报
- 用户创作中心：作品发布、点赞、评论、收藏、浏览历史
- 收藏与浏览历史管理

### 🖥️ 管理后台

- 独立 `admin-frontend`（Vue3 + Vite + Element Plus）管理后台前端，开发端口 `3000`
- 自定义 Admin API（`/api/admin/*`）：用户管理、论坛管理、创作审核、操作日志等

***

## 🏗️ 系统架构

### 整体架构

新版 Agent 使用 canonical `/api/v1/`，Nginx 将该路径转发到 Agent 8010；无 Nginx 的同源开发模式由 Django 按 `CANONICAL_AGENT_SERVICE_URL` 代理。旧 `/api/agent/`、8001 服务与 `AGENT_SERVICE_URL` 配置已退役。Neo4j/Chroma 是知识图谱与检索资产存储，不属于 Agent HTTP 入口；新版通过显式工具读取图谱/RAG，LLM 统一读取 `LLM_*` 配置。

```mermaid
flowchart TB
    subgraph FE ["用户层"]
        UF["用户前端<br/>HTML5 + CSS3 + JS"]
        AF["管理后台前端<br/>Vue3 + Vite"]
    end

    NG["Nginx 网关<br/>端口 80 统一入口"]

    FE --> NG

    subgraph RT ["Nginx 路由"]
        R1["/ 前端 SPA"]
        R2["/api/ Django API"]
        R3["/api/v1/ canonical Agent"]
        R4["/vue-admin/ 管理后台"]
        R5["/admin/ Django Admin"]
        R6["/static/ 静态资源"]
        R7["/media/ 媒体文件"]
    end

    NG --> RT

    Django["Django 后端<br/>端口 8000"]
    Agent["Canonical Agent FastAPI<br/>端口 8010"]

    R1 --> FES["frontend/ 静态文件"]
    R2 --> Django
    R3 --> Agent
    R4 --> ADS["backend/admin_static/"]
    R5 --> Django
    R6 --> STC["staticfiles 命名卷 / 后端静态资源"]
    R7 --> MED["backend/media/ Nginx 直接服务"]

    subgraph DATA ["数据与中间件层"]
        MySQL["MySQL<br/>Django 业务数据 + Agent 状态库"]
        Redis["Redis<br/>Django 会话/缓存/任务 broker"]
        Neo4j["Neo4j 知识图谱<br/>Agent 可选"]
        Chroma["ChromaDB 向量库<br/>Agent 可选"]
        SQLite["SQLite checkpoint<br/>Agent 执行现场"]
        LLM["LLM Provider<br/>云 API 或本地 Ollama 按配置"]
    end

    Django --> MySQL
    Django --> Redis
    Agent --> MySQL
    Agent --> Neo4j
    Agent --> Chroma
    Agent --> SQLite
    Agent -->|主推理| LLM
    Agent -.HTTP API.-> Django
```

### 技术栈全景

| 层级                 | 技术栈                                                                                           |
| :----------------- | :-------------------------------------------------------------------------------------------- |
| **Frontend**       | HTML5, CSS3, JavaScript, 高德地图 API / 百度地图 API                                                  |
| **Admin Frontend** | Vue3 3.5, Vite 8, Element Plus 2.14, Pinia 3, Vue Router 4.6, axios 1.16, Sass 1.99 |
| **Backend**        | Django 4.2, DRF 3.16, MySQL 8.0, Redis 7.0, bleach, jieba                                    |
| **Agent**          | FastAPI 0.134, Pydantic, LangGraph, ChromaDB, sentence-transformers |
| **AI**             | OpenAI, DashScope, DeepSeek, 智谱 GLM, Moonshot, Ollama (多厂商切换)                                 |

### Agent 系统架构

Agent 是持久化 Harness：HTTP 入口校验 Django 登录态与会话归属后创建 Run，执行内核（LangGraph `create_agent` + 中间件）在统一预算内组装上下文、调用模型、按 `tool_call_id` 关联工具结果；需要用户补充信息时以 `ask_user` 挂起并落检查点，回答后从挂起点恢复。Transcript 保存完整对话，事件经 SSE 投影，终态写入失败通知。规划工具维护带版本的工作稿，报告在独立 Run 中只读工作稿并发布 HTML 成果。

```mermaid
flowchart TD
    IN["用户输入 / 操作"]
    API["api_v1 校验<br/>登录态与会话归属"]
    RUN["Run 创建与预算<br/>状态机 / 租约 / 取消"]
    CTX["上下文组装<br/>Transcript 窗口 + 摘要 + 技能目录"]
    MODEL["模型步<br/>ProviderRuntimeModel"]
    ASK["ask_user 挂起<br/>检查点落盘"]
    TOOLS["工具执行<br/>规划 / 图谱 / RAG / 地图天气 / 网页"]
    OUT["SSE 事件与 Transcript<br/>content / done / error"]

    IN --> API --> RUN --> CTX --> MODEL
    MODEL -->|需要澄清| ASK -->|用户回答| CTX
    MODEL -->|工具调用| TOOLS --> MODEL
    MODEL -->|终答| OUT --> RET["返回用户"]
```

***

## 📂 项目结构

```
shaanxi-heritage-ai-platform/
├── Agent/                    # 🤖 AI Agent 服务 (FastAPI)
│   ├── api_v1/               # canonical HTTP API、工具装配与旅行工作流
│   ├── runtime/              # Agent Harness、模型 provider、Run loop
│   ├── domain/               # 非遗旅行、规划草稿、行程与报告领域模型
│   ├── threads/              # Thread、Transcript 与恢复状态
│   ├── context/              # canonical 上下文组装
│   ├── knowledge/            # 新版知识检索与已发布语料
│   ├── infrastructure/      # 数据库、地图/天气/MCP provider、报告渲染
│   ├── personalization/     # 用户偏好与来源追溯
│   └── tests/                # 新版分层测试
│
├── backend/                  # 🖥️ Django 后端服务
│   ├── heritage_api/         # 核心应用
│   │   ├── api/              # API 视图层
│   │   ├── models.py         # 核心模型 (Heritage/News/Policy)
│   │   ├── user_models.py    # 用户模型
│   │   ├── forum_models.py   # 论坛模型
│   │   ├── creation_models.py# 创作模型
│   │   └── serializers/      # 序列化器
│   └── heritage_project/     # 项目配置
│
├── frontend/                 # 🎨 用户前端 (HTML5/CSS3/JS)
│   ├── pages/                # HTML 页面
│   ├── js/                   # JavaScript（core / components / pages / shared）
│   ├── css/                  # 样式文件
│   └── lib/                  # 本地第三方脚本与工具
│
└── admin-frontend/           # 🛠️ 管理后台前端 (Vue3 + Vite)
    ├── src/
    ├── index.html
    ├── package.json
    └── vite.config.js
```

***

## 🚀 快速开始

### Docker Compose（唯一运行方式）

```bash
git clone https://github.com/Elaine-one/shaanxi-heritage-ai-platform.git
cd shaanxi-heritage-ai-platform

# 1. 准备配置（根 .env 是基础设施账号密码的唯一来源，compose 缺密码会直接报错）
cp .env.example .env
cp Agent/.env.example Agent/.env
cp backend/.env.example backend/.env
# 按需修改模板中的模型、地图等外部服务凭据；基础设施口令默认值仅适合本机。

# 2. 生成本机自签 TLS 证书（幂等；需要 openssl，Git Bash/Linux/macOS 通常自带）
bash scripts/generate-local-cert.sh

# 3. 启动整套服务（MySQL、Redis、Neo4j、MinIO、Agent、Django、Nginx）
docker compose up --build
```

访问 <https://localhost>（自签证书，浏览器提示不受信任时选择继续访问）。
所有 `docker compose` 子命令都需要根 `.env` 存在。MySQL 映射在 3307，避免与本机 3306 冲突。

启动说明：

- `init-permissions` 一次性服务会自动准备非 root 容器（uid 10001）可写的宿主目录/命名卷
  （`Agent/data/runtime`、`Agent/logs`、`backend/media`、`backend/logs`、`staticfiles`），
  不依赖人工 `chown`，也兼容旧数据卷。
- MySQL 首次初始化只创建 `heritage_db`、`heritage_agent_v1` 两个空库及应用账号；表结构由
  Django `migrate` 与 Agent 迁移器自动创建。
- **数据与代码分离**：仓库不包含任何业务数据、数据库备份/转储、用户上传媒体、知识语料索引、
  嵌入模型、运行记录或报告产物。空库启动后页面显示合理空状态；需要业务内容时由部署方在本地
  自行导入（例如 `backend/` 下的 `python manage.py import_heritage_data`，见
  [`backend/README.md`](backend/README.md)）。
- **知识问答（RAG）默认未装配**：`Agent/.env.example` 已注释三键
  `AGENT_DEV_PUBLISHED_CORPUS_ID / AGENT_DEV_KNOWLEDGE_PERSIST_DIR / AGENT_DEV_KNOWLEDGE_MODEL_PATH`。
  准备好本地资产（见 [`Agent/data/README.md`](Agent/data/README.md)）后取消注释并重启 Agent；
  未配置时服务可正常启动，知识检索工具不可用。
- `/vue-admin/` 管理后台前端源码在 `admin-frontend/`，构建产物不入库：需要时在本地执行
  `cd admin-frontend && npm ci && npm run build`（输出 `backend/admin_static/`）后重启 nginx。
- 后端 `backend/.env` 的 `BAIDU_MAP_AK` 用于地图页；留空/占位时地图服务不可用（页面会给出空/错误状态），不影响名录等其他功能。
- Docker Compose 会对 `env_file` 中的值做变量插值：含 `$` 的密钥请用单引号包裹或转义（否则如 `$c` 会被当作变量替换）；基础设施口令请避免使用未转义的 `$`。
- 默认镜像包含本地知识检索依赖（BGE + Chroma）；如需更轻的镜像：
  `INSTALL_KNOWLEDGE=0 docker compose build agent`。

> 已有数据卷时修改根 `.env` 的密码**不会**自动同步到库内账号：MySQL/Neo4j 只在首次初始化时
> 建账号。需要改密时先在库内执行 `ALTER USER`（Neo4j 用 `ALTER CURRENT USER SET PASSWORD FROM ...`），
> 或停服后删除数据卷重建（会丢数据）。

### 测试入口

```bash
# Agent 分层测试（从仓库根执行；默认门类为 unit/component/api/contract）
pytest Agent/tests/unit Agent/tests/component Agent/tests/api Agent/tests/contract

# Django 后端测试（SQLite 隔离库）
cd backend && python manage.py test heritage_api.tests --settings=heritage_project.test_settings

# 前端单测（Node 内置测试运行器）
node --test frontend/tests/unit/*.test.cjs
```

### 访问地址

| 服务          | Compose 地址（仅本机回环）                          |
| :---------- | :---------------------------------------------- |
| 🌐 前端首页     | <https://localhost>                              |
| 🤖 Agent 文档 | <https://localhost/api/v1/docs>                  |
| 📡 Django API | <https://localhost/api>                          |
| 🗄️ MinIO 控制台 | <http://127.0.0.1:9001>                         |
| 🛠️ 调试端口（仅本机） | Django `127.0.0.1:8001` / Agent `127.0.0.1:8011` |

***

## 🔧 配置说明

模板只列需要本机决定的键，其余（采样温度、超时、重试、流式、单次输出上限、
数据库连接位置、Run 安全上限）都有内置默认值。

```bash
# backend/.env：Django 凭据与业务库账号
DJANGO_SECRET_KEY=...
DB_USER=...
DB_PASSWORD=...
BAIDU_MAP_AK=...

# Agent/.env：模型端点与外部服务凭据
LLM_PROVIDER=openai_compatible
LLM_API_KEY=...
LLM_BASE_URL=...
LLM_MODEL=...
AMAP_API_KEY=...
NEO4J_PASSWORD=...
```

### 多厂商 LLM 配置

模型统一走 OpenAI-compatible 接口，`LLM_PROVIDER` 可选已登记服务商
（`dashscope`、`zhipu`、`openai_compatible` 等），换模型只改这一组 `LLM_*`
变量。完整说明见 [`Agent/README.md`](Agent/README.md)。

***

## 📚 文档导航

| 文档                                        | 说明              |
| :---------------------------------------- | :-------------- |
| [📖 Agent 文档](Agent/README.md)            | Agent 系统详细文档    |
| [🖥️ Backend 文档](backend/README.md)       | 后端服务详细文档        |
| [📋 Backend 更新日志](backend/CHANGELOG.md)   | Backend 版本更新记录  |
| [🎨 Frontend 文档](frontend/README.md)      | 前端服务详细文档        |
| [📋 Frontend 更新日志](frontend/CHANGELOG.md) | Frontend 版本更新记录 |

***

## 🤝 贡献指南

欢迎提交 Issue 和 Pull Request！

1. Fork 本仓库
2. 创建特性分支 (`git checkout -b feature/AmazingFeature`)
3. 提交更改 (`git commit -m 'Add some AmazingFeature'`)
4. 推送到分支 (`git push origin feature/AmazingFeature`)
5. 创建 Pull Request

***

## 📄 许可证

本项目以 **GNU General Public License v3.0** 发布，见根目录 [`LICENSE`](LICENSE)。

***

## 📬 联系方式

- **项目维护者**: elaine
- **项目链接**: [GitHub Repository](https://github.com/Elaine-one/shaanxi-heritage-ai-platform)

***

<p align="center">
  <sub>Built with ❤️ for Shaanxi Intangible Cultural Heritage</sub>
</p>
