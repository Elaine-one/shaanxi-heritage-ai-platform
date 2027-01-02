# 非遗问答与旅行规划

Agent 通过 FastAPI 为访客网站提供两种服务。浏览项目时，访客可以向非遗小助手提问，查看平台资料支持的回答及出处。准备出行时，登录用户可以在同一段对话里补充条件、比较路线、修改行程并保存攻略。

| | 悬浮问答 | 智能规划 |
| --- | --- | --- |
| 入口 | 页面上的非遗小助手 | 个人中心、完整工作台 |
| 所需信息 | 当前问题和最多三轮历史问答 | 出发地、日期、交通、兴趣等出行条件 |
| 处理方式 | 区分平台资料与一般文化说明 | 模型选择工具，核实地点和路线，逐步更新行程 |
| 断开连接 | 断开事件流会取消本次问答 | 可以重新订阅进度，继续原会话 |

## 服务架构

![Agent 总体架构图](docs/assets/diagrams/architecture/overview.svg)

问答在一次请求内完成。规划可能持续多轮，服务将对话和行程分开保存。用户补充条件后，助手可以沿用已确认的内容，只修改受影响的安排。每版攻略关联生成时的行程，后续修改不会覆盖旧版。

[架构总览](docs/architecture/overview.md) · [知识检索](docs/features/knowledge.md) · [行程与攻略](docs/features/planning.md)

## 指定本次委托的材料和工具范围

调用 `POST /api/v1/threads/{thread_id}/runs` 时，省略 `scope` 继续使用常规会话。需要独立处理材料时可在请求中传入 `scope`。下例只读取同一会话中的一条消息，使用前将示例 ID 换成会话记录返回的 `message_id`。

```json
{
  "user_input": "把这段材料改成听众能复述的三句话。",
  "scope": {
    "message_ids": ["00000000-0000-4000-8000-000000000001"],
    "allowed_tools": []
  }
}
```

- 提供 `scope` 后，本轮只自动装配当前消息和显式引用。可按顺序引用最多 32 条同会话消息，可另传 `revision_id` 引用当前工作版本的活动与时间。缺失、跨会话、超出装配预算或版本已变化时，本轮失败。需要重新选择材料，不自动换用其他版本。
- `allowed_tools` 默认是空列表。传入工具名只能收窄当前权限，不能授予额外权限。延迟工具仍需通过可用的 `search_tools` 或 `load_skill` 发现。获准的工具仍可以查询其他信息或产生业务写入。若要求只看指定材料，应保持列表为空。
- 同一次发送重试须沿用原 `request_id`、问题和范围。不能与继续规划或报告动作同时提交。本轮仍会保存对话记录，下一次常规会话可以使用这些记录。需要依赖历史授权或前置限制时，应一并引用相关原文。该选项控制信息供给与可用操作，不验证回答里的事实推断。

## 本地开发

运行整站请参阅[快速开始](../README.md#快速开始)。单独启动服务需要 Python 3.11、uv、可用的 Django 身份接口和独立的 MySQL 数据库 `heritage_agent_v1`。

### 1. 准备环境

从仓库根目录执行。需要本地语料检索时，在同步命令末尾加上 `--extra knowledge`。

```bash
cp -n Agent/.env.example Agent/.env
uv sync --project Agent --locked --group dev
```

### 2. 配置服务

按照[配置模板](.env.example)填写 `Agent/.env`。进程环境变量优先，修改配置后重启服务。直接运行时，监听地址和端口只从进程环境读取。如需修改，请在启动前设置 `AGENT_DEV_HOST` 和 `AGENT_DEV_PORT`。

- **模型与身份**　填写模型名称、服务商、密钥和 Django 会话校验地址。自定义模型接口还需要 `LLM_BASE_URL`。从宿主机连接 Compose 开发环境中的 Django 时，将 `AGENT_DEV_IDENTITY_VERIFY_URL` 中的端口改为 `8001`。
- **任务状态**　设置 `AGENT_DB_*` 和可写的 `AGENT_CHECKPOINT_DB`。从宿主机连接开发容器中的 MySQL 时使用端口 `3307`。`AGENT_RUN_*` 控制执行时限、工具轮次与模型用量。
- **旅行工具**　地图与天气查询需要启用相应工具并配置高德密钥。生成和读取完整攻略需要连接 MinIO。

### 3. 启动与检查

```bash
uv run --project Agent --no-sync \
  python -m Agent.bootstrap.dev_server
```

直接启动的默认地址为 `http://127.0.0.1:8010`，Compose 开发环境映射到宿主机的 `8011` 端口。`/api/v1/docs` 提供接口文档。`/api/v1/health/live` 检查进程响应，`/api/v1/health/ready` 当前检查 Agent MySQL 连接和迁移账本的完整性。身份校验、模型调用、知识查询和报告存取需分别验证。

## 知识查询与人工维护

站点问答依赖已发布的语料、对应的 Chroma 索引和本地嵌入模型。未启用检索时服务仍可启动，问答接口会返回 `KNOWLEDGE_DEGRADED`。旅行规划还可通过只读查询获取 Neo4j 中的项目关系。项目档案描述文化背景，指定日期的演出、体验和预约条件需要另行核实。

服务不会在启动或对话时自动导入业务目录、建立索引或发布图谱。准备[本地数据目录](data/README.md)后，按[语料与图谱维护说明](docs/features/knowledge.md#维护命令配置)检查数据源、权限和发布版本。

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
