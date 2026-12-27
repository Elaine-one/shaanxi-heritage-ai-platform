# 非遗问答与旅行规划

Agent 通过 FastAPI 为访客网站提供两种服务。浏览项目时，访客可以随时提问并查看出处。准备出行时，登录用户可以在同一段对话里补充条件、比较路线、修改行程并保存攻略。

| | 悬浮问答 | 智能规划 |
| --- | --- | --- |
| 入口 | 站点页面右下角 | 个人中心、完整工作台 |
| 所需信息 | 当前问题和最近三轮问答 | 出发地、日期、交通、兴趣等出行条件 |
| 处理方式 | 检索已发布的公开资料，按证据作答 | 模型选择工具，核实地点和路线，逐步更新行程 |
| 断开连接 | 断开事件流会取消本次问答 | 可以重新订阅进度，继续原会话 |

## 服务架构

![Agent 总体架构图](docs/assets/diagrams/architecture/overview.svg)

问答在一次请求内完成。规划可能持续多轮，服务将对话和行程分开保存。用户补充条件后，助手可以沿用已确认的内容，只修改受影响的安排。每版攻略关联生成时的行程，后续修改不会覆盖旧版。

[架构总览](docs/architecture/overview.md) · [知识检索](docs/features/knowledge.md) · [行程与攻略](docs/features/planning.md)

## 本地开发

运行整站请参阅[快速开始](../README.md#快速开始)。单独启动服务需要 Python 3.11、uv、可用的 Django 身份接口和独立的 MySQL 数据库 `heritage_agent_v1`。

### 1. 准备环境

从仓库根目录执行。需要本地语料检索时，在同步命令末尾加上 `--extra knowledge`。

```bash
cp -n Agent/.env.example Agent/.env
uv sync --project Agent --locked --group dev
```

### 2. 配置服务

按照[配置模板](.env.example)填写 `Agent/.env`。进程环境变量优先，修改配置后重启服务。

- **模型与身份**　填写模型名称、服务商、密钥和 Django 会话校验地址。自定义模型接口还需要 `LLM_BASE_URL`。
- **任务状态**　设置 `AGENT_DB_*` 和可写的 `AGENT_CHECKPOINT_DB`。从宿主机连接开发容器中的 MySQL 时使用端口 `3307`。`AGENT_RUN_*` 控制执行时限、工具轮次与模型用量。
- **旅行工具**　地图与天气查询需要启用相应工具并配置高德密钥。生成和读取完整攻略需要连接 MinIO。

### 3. 启动与检查

```bash
uv run --project Agent --no-sync \
  python -m Agent.bootstrap.dev_server
```

默认地址为 `http://127.0.0.1:8010`。在 `/api/v1/docs` 查看接口。`/api/v1/health/live` 检查进程响应，`/api/v1/health/ready` 检查服务就绪状态。模型、地图等外部服务需分别验证。

## 知识查询与人工维护

语料检索需要已发布的语料版本、匹配的索引和嵌入模型。旅行规划还可通过只读账号查询 Neo4j 中的项目关系。项目档案描述文化背景，指定日期的演出、体验和预约条件需要另行核实。

服务启动和对话均不会导入数据。准备[本地数据目录](data/README.md)后，按[语料与图谱维护说明](docs/features/knowledge.md#维护命令配置)检查数据源、权限和发布版本。

## 目录结构

```text
Agent/
├── bootstrap/          # 启动与配置
├── api_v1/             # 请求与事件流
├── orchestration/      # 问答与规划
│   └── report/         # 攻略交付
├── runtime/            # 任务执行
│   ├── loop/           # 模型与工具
│   ├── checkpointing/  # 中断恢复
│   └── model_provider/ # 模型调用
├── threads/            # 会话管理
├── domain/             # 行程规则
├── core/               # 公共接口
├── context/            # 上下文选择
├── prompts/            # 提示词
├── skills/             # 任务指南
├── tools/              # 工具集
├── knowledge/          # 语料与检索
├── personalization/    # 长期偏好
├── infrastructure/     # 存储与外部服务
├── observability/      # 日志与诊断
├── data/               # 本地数据
├── scripts/            # 数据维护
├── tests/              # 自动化测试
└── docs/               # 技术文档
```

## 测试

[测试指南](tests/README.md)分别介绍离线测试、独立 MySQL 实例、知识检索评估和浏览器验证。涉及用户交互时，重点验证暂停后继续、重复提交和重新连接。
