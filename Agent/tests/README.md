# Agent 测试指南

修改行程规则时，可以先运行规划测试。涉及会话恢复、数据库写入或真实模型时，再准备对应环境。以下命令从仓库根目录执行。

## 测试分层

```text
Agent/tests/
├── unit/              # 函数与规则
├── api/               # 身份与事件流
├── contract/          # 跨模块约定
│   ├── runtime/       # 模型与工具
│   ├── checkpointing/ # 保存与恢复
│   ├── knowledge/     # 检索与图谱
│   ├── planning/      # 行程和交通
│   └── report/        # 攻略交付
├── integration/       # 数据库与索引
├── e2e/               # 浏览器交互
├── evaluation/        # 模型评估
├── acceptance/        # 场景验收
├── fixtures/          # 样本与回放
└── support/           # 环境与工具
```

## 离线测试

使用 Python 3.11 和 uv。初次准备测试环境时，安装开发依赖和 Chroma 索引测试依赖。已有完整知识环境时，可直接复用其中的 Python，避免重新同步移除模型依赖。

```bash
uv sync --project Agent --locked \
  --group dev --group vector-tests
uv run --project Agent --no-sync \
  python -m pytest \
  Agent/tests/unit Agent/tests/api \
  Agent/tests/contract -q --tb=short \
  -o log_cli=false -p no:cacheprovider
```

## 选择测试范围

以下命令使用 Agent 虚拟环境中的 Python。日常改动先选择对应的目录。默认测试使用替身或临时存储，涉及真实服务时还需单独验证。

```bash
# 修改行程规则
python -m pytest Agent/tests/contract/planning -q

# 修改知识查询
python -m pytest Agent/tests/contract/knowledge -q

# 只检查测试能否被发现
python -m pytest Agent/tests --collect-only -q
```

[回放样本](fixtures/replay/README.md)可复现固定模型响应，行程写入仍会实际执行。[场景验收](acceptance/README.md)涉及业务库、报告对象或外部模型，运行前先核对隔离范围。

## MySQL 集成

1. 本机需有 MySQL 8 的 `mysqld`。运行 `python scripts/harness_test_mysql.py start --help` 查看选项。`start` 需要 `--mysqld` 指向可执行文件，`--root` 指向尚不存在的独立目录。
2. 创建隔离实例后，检查生成的 `test.env`。检查点文件应位于测试实例目录，用户记忆使用该实例的 MySQL 测试库。
3. 在独立 PowerShell 会话中将 `AGENT_DB_ENV_FILE` 设为 `test.env` 的绝对路径。确保进程未继承其他 `AGENT_DB_*` 连接参数或 `AGENT_CHECKPOINT_DB`，测试加载器不会覆盖已有非空值。

```powershell
python -m pytest Agent/tests/integration --db-env-file "$env:AGENT_DB_ENV_FILE" -q -o log_cli=false
```

测试在写入前核对 MySQL 实例编号、专用标记和库名。完成后可用同一脚本的 `stop --root` 指定原实例目录关停，数据与凭据文件会保留。

## 本地知识质量

[检索题集](fixtures/knowledge/retrieval_cases.json)覆盖项目名、术语、别名、改写与域外负例。先按[知识服务说明](../docs/features/knowledge.md#核对发布结果)核对发布版本，确认题集中的项目编号与目标目录一致。语料探针还需 `knowledge` 依赖、本地 BGE 模型和已有 Chroma 集合。

```powershell
$env:AGENT_TEST_KNOWLEDGE_COLLECTION = 'kb-<已发布revision_id>'
python -m pytest Agent/tests/integration/test_local_knowledge_quality.py `
  -k test_local_retrieval_quality -q -o log_cli=true --log-cli-level=INFO
```

探针检查前五条结果中是否命中目标项目及所需术语，并检查域外问题能否得到空结果。它不会导入或发布语料。小样本回归结果不能代表整体问答准确率。

同一文件还包含旧图谱关系清理的回归测试。仅在独立图谱环境显式设置 `AGENT_TEST_LOCAL_GRAPH=1` 并单独选择 `test_graph_reconciliation_preserves_manual_and_history_links`。该测试先用在线配置查询图谱，再用维护连接在回滚事务中写入合成节点，需同时核对两套连接和目录快照。当前目录图谱的整体发布需另行验证。

## 网站与真实模型

前端离线测试见 [frontend/tests](../../frontend/tests/README.md)。`Agent/tests/e2e` 下的浏览器测试需要 Playwright 和可用的浏览器，默认使用 Edge。设置 `HERITAGE_E2E_BROWSER=1` 后，可单独选择模拟接口的页面测试或受控规划旅程。

受控规划旅程还需要 Django 环境，并将 `AGENT_E2E_DB_ENV_FILE` 指向[隔离实例](#mysql-集成)的 `test.env`。旅程会启动临时服务，需空出 `8977` 和 `8011` 端口。Compose 开发环境已占用 `8011` 时，可用 `AGENT_E2E_CANONICAL_PORT` 指定其他空闲端口。默认模型替身只验证交互流程。受控旅程使用内存报告存储，不能同时启用 MinIO 连接配置。真实模型验证另见[场景验收](acceptance/README.md#真实服务与数据隔离)。

身份接口的隔离测试见 [Django 测试](../../backend/README.md#测试)。
