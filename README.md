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
    Celery["Celery Worker / Beat<br/>独立进程 需单独启动"]
    Agent["Canonical Agent FastAPI<br/>端口 8010"]

    R1 --> FES["frontend/ 静态文件"]
    R2 --> Django
    R3 --> Agent
    R4 --> ADS["backend/admin_static/"]
    R5 --> Django
    R6 --> STC["backend/static/ Nginx 直接服务"]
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
    Django -.异步任务.-> Celery
    Celery -.broker.-> Redis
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
| **Frontend**       | HTML5, CSS3, JavaScript, 高德地图 API / 百度地图 API, MaxKB, Dify                                     |
| **Admin Frontend** | Vue3 3.5, Vite 8, Element Plus 2.14, Pinia 3, Vue Router 4.6, axios 1.16, Sass 1.99 |
| **Backend**        | Django 4.2, DRF 3.16, MySQL 8.0, Redis 7.0, Celery, bleach, jieba                             |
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
│   └── lib/                  # 第三方嵌入 (MaxKB/Dify)
│
└── admin-frontend/           # 🛠️ 管理后台前端 (Vue3 + Vite)
    ├── src/
    ├── index.html
    ├── package.json
    └── vite.config.js
```

***

## 🚀 快速开始

### 环境要求

| 组件      | 版本     | 用途                |
| :------ | :----- | :---------------- |
| Python  | 3.11+  | Agent 与后端运行环境 |
| Node.js | 18+    | admin-frontend 构建 |
| MySQL   | 8.0+   | 数据存储              |
| Redis   | 6.0+   | 缓存与会话             |
| Neo4j   | 5.0+   | 知识图谱存储（可选）   |

### 安装部署

```bash
# 1. 克隆项目
git clone https://github.com/Elaine-one/shaanxi-heritage-ai-platform.git
cd shaanxi-heritage-ai-platform

# 2. 安装后端依赖
pip install -r backend/requirements.txt
pip install -r Agent/requirements.txt

# 3. 配置环境变量
cp backend/.env.example backend/.env
cp Agent/.env.example Agent/.env

# 4. 初始化数据库
cd backend && python manage.py migrate

# 5. 启动服务
# 终端1: Django 后端
cd backend && python manage.py runserver

# 终端2: 新版 Agent 服务（Canonical API，监听 8010）
# 需在仓库根目录、装有 Agent 依赖的 Conda 环境激活后运行（详见 Agent/README.md）
python -m Agent.bootstrap.dev_server

# 终端3: 管理后台前端 (开发模式，端口 3000)
cd admin-frontend && npm install && npm run dev

# 终端3 (备选): 管理后台前端构建生产包
# cd admin-frontend && npm install && npm run build
# 构建产物输出到 backend/admin_static/，通过 Django /vue-admin/ 访问
```

### 访问地址

| 服务          | 地址                           | 说明                    |
| :---------- | :--------------------------- | :-------------------- |
| 🌐 前端首页     | <http://localhost:8000>      | 主界面                   |
| 📡 API 文档   | <http://localhost:8000/api>  | RESTful API           |
| 🤖 Agent 文档 | <http://localhost:8010/api/v1/docs> | Canonical FastAPI 文档            |
| 🛠️ 管理后台开发 | <http://localhost:3000>      | admin-frontend (开发模式) |
| 🛠️ 管理后台生产 | <http://localhost:8000/vue-admin/> | admin-frontend (生产模式) |

***

## 🔧 配置说明

### 必需配置项

```bash
# backend/.env
DJANGO_SECRET_KEY=your_secret_key
DB_PASSWORD=your_db_password
REDIS_HOST=127.0.0.1
BAIDU_MAP_AK=your_baidu_ak
CANONICAL_AGENT_SERVICE_URL=http://127.0.0.1:8010

# Agent/.env
LLM_PROVIDER=dashscope
LLM_API_KEY=your_api_key
LLM_MODEL=qwen-plus

# 地图服务 (Agent)
AMAP_API_KEY=your_amap_api_key
MAP_PROVIDER=amap          # amap | baidu
```

### 多厂商 LLM 配置

| 厂商               | LLM\_PROVIDER | 默认模型           |
| :--------------- | :------------ | :------------- |
| 通义千问 (DashScope) | `dashscope`   | qwen-plus      |
| 智谱 GLM           | `zhipu`       | glm-4          |
| DeepSeek         | `deepseek`    | deepseek-chat  |
| OpenAI           | `openai`      | gpt-4o         |
| Moonshot         | `moonshot`    | moonshot-v1-8k |
| Ollama           | `ollama`      | llama3         |

> 模型配置只维护一套 `LLM_*` 环境变量；Run 限额使用 `AGENT_RUN_*`。完整说明见 [`Agent/README.md`](Agent/README.md) 与 [`Agent/docs/v1.0/`](Agent/docs/v1.0/README.md)。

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
