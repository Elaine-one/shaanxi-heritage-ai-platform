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
uv run --project Agent --no-sync\
  python -m pytest\
  Agent/tests/unit Agent/tests/api\
  Agent/tests/contract -q --tb=short\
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

[回放样本](fixtures/replay/README.md)可复现固定模型响应。[场景验收](acceptance/README.md)用于检查跨步骤的用户行为。

## MySQL 集成

1. 运行 `python scripts/harness_test_mysql.py start --help` 查看创建方式，为测试准备独立目录。
2. 创建隔离实例后，检查生成的 `test.env`。检查点文件应位于测试实例目录，用户记忆使用该实例的 MySQL 测试库。
3. 在 PowerShell 中将 `AGENT_DB_ENV_FILE` 设为该文件的绝对路径，再执行以下命令。

```powershell
python -m pytest Agent/tests/integration`
  --db-env-file "$env:AGENT_DB_ENV_FILE"`
  -q -o log_cli=false
```

测试在写入前核对 MySQL 实例编号、专用标记和库名。不要把开发库配置用于测试。手工配置时还需指定 `AGENT_CHECKPOINT_DB`，用户记忆存放在 `user_memory_facts` 表中。

## 本地知识质量

[检索题集](fixtures/knowledge/retrieval_cases.json)覆盖项目名、术语、别名、改写与域外负例。先用维护命令 `status` 核对发布版本，再选择已有集合。

```powershell
$env:AGENT_TEST_KNOWLEDGE_COLLECTION = 'kb-<已发布revision_id>'
$env:AGENT_TEST_LOCAL_GRAPH = '1'
python -m pytest Agent/tests/integration/test_local_knowledge_quality.py `
  -q -o log_cli=true --log-cli-level=INFO
```

语料探针从在线配置读取本地 BGE 与索引路径，不创建集合、不导入或发布。记录分组 Recall@5 和域外空召回。图谱探针读取维护配置，在必定回滚的事务中使用合成节点，验证清理范围、人工/历史关系保留及关联师承关系时保留人物简介。

这是本地小样本回归基准，不代表广泛问答准确率。更换嵌入模型、语料或切块策略后须重评阈值。发布元数据与索引对账另用 `sync_heritage_corpus evaluate`。

## 网站与真实模型

前端离线测试见 [frontend/tests](../../frontend/tests/README.md)。运行浏览器旅程前，按 [MySQL 集成](#mysql-集成)的步骤生成隔离实例的 `test.env`。将 `AGENT_E2E_DB_ENV_FILE` 设为该文件的绝对路径，并设置 `HERITAGE_E2E_BROWSER=1`。收费模型探针按 evaluation 模块的帮助及许可执行，默认不启动。

身份接口的隔离测试见 [Django 测试](../../backend/README.md#测试)。
