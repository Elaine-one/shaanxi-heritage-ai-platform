# Agent 测试

[Agent 服务](../README.md) · [持续集成](../../.github/workflows/ci.yml)

所有命令默认从仓库根目录执行。使用 Python 3.11 和 uv。以下配置与 CI 一致，包含 Chroma 索引测试所需的依赖。若已使用完整的本地知识环境，直接使用该环境的 Python，避免重新同步时移除模型依赖。

```bash
uv sync --project Agent --locked --group dev --group vector-tests
uv run --project Agent --no-sync python -m pytest Agent/tests/unit Agent/tests/api Agent/tests/contract -q --tb=short -o log_cli=false -p no:cacheprovider
```

## 选择测试范围

以下示例中的 `python` 指 Agent 虚拟环境中的解释器。只检查收集情况时可以使用 `python -m pytest Agent/tests --collect-only -q`。

默认回归使用替身或临时存储，不调用收费模型或写真实业务库。部分 BGE 测试需要本地模型，跳过原因以实际输出为准。契约测试通过不代表外部服务、真实模型规划质量或跨存储恢复全部验收。

```powershell
python -m pytest Agent/tests/contract/knowledge/test_heritage_tools.py Agent/tests/contract/knowledge/test_heritage_query_source.py Agent/tests/contract/knowledge/test_graph_current_reconciliation.py -q
```

两个 `heritage_*` 文件承接图谱项目查询与事实读取，历史证据兼容与在线工具注册分别验证。

## 测试分层

| 目录 | 范围 |
| --- | --- |
| `unit` | 纯函数与局部规则 |
| `api` | HTTP/SSE、身份与组合根接缝 |
| `contract` | 工具、领域、恢复、来源和错误边界 |
| `integration` | 隔离 MySQL，或另行 opt-in 的本地知识探针 |
| `e2e` | 显式启用的浏览器旅程 |
| `evaluation` | 质量评估和明确 opt-in 的真实供应方探针 |
| `fixtures` | 合成数据、固定题集与进程 worker |

新增测试按上面的分层选择目录。行为变更需更新对应断言；失败要定位原因，不能通过删除断言或跳过测试掩盖。移动旧测试时，先确认等价覆盖、可收集并实际运行。

`contract` 内部按被测生产模块域分子目录：`runtime`（循环/内核/状态/工具晋升/错误恢复/事件/导出面）、`models`（模型供应方）、`checkpointing`（检查点/回放/恢复/journal/spill）、`threads`、`lifecycle`（退役与操作员命令）、`persistence`（存储组合/对象存储）、`context`（上下文装配/研究投影/记忆）、`knowledge`（语料/图谱/传承证据/Chroma 隔离）、`tools`（工具边界与发现/搜索供给）、`planning`（规划域/行程/高德 MCP）、`report`（报告渲染与结算）、`surface`（前端表面守卫）。共享替身 `_runtime_fakes.py`、`_travel_planning_fakes.py`、`matrix_map_digest.json` 与 5 个元测试（acceptance 脚本编译、matrix 条目、perf 基线、MySQL/e2e 库隔离）保留在 `contract` 根；新增契约测试先选子域，无匹配域再放根目录并与对应生产模块域对齐。

## MySQL 集成

只接受显式隔离实例，不读取开发库配置。通过 `python scripts/harness_test_mysql.py start --help` 查看创建命令，使用新实例目录。生成的 `test.env` 已同时包含隔离的 `AGENT_CHECKPOINT_DB` 与 `AGENT_USER_MEMORY_DB`（位于该实例根目录，不会读取真实运行时文件）。将 PowerShell 环境变量 `AGENT_DB_ENV_FILE` 设为该实例的 `test.env` 绝对路径，再运行：

```powershell
python -m pytest Agent/tests/integration --db-env-file "$env:AGENT_DB_ENV_FILE" -q -o log_cli=false
```

若手工提供自己的隔离 MySQL 配置，必须同时设置 `AGENT_DB_ENV_FILE` 与 `AGENT_CHECKPOINT_DB`（以及 `AGENT_USER_MEMORY_DB` 或让其与检查点同目录默认派生），否则持久化组合测试会因缺少检查点路径明确失败。fixture 在迁移或写入前核对 server_uuid、专用 marker 与库名。不可把 `Agent/.env` 用作测试配置；停止实例后保留数据供回查。

## 本地知识质量

[检索题集](fixtures/knowledge/retrieval_cases.json)覆盖项目名、术语、别名、改写与域外负例。先用维护命令 status 核对发布 revision，再显式选择已有 collection：

```powershell
$env:AGENT_TEST_KNOWLEDGE_COLLECTION = 'kb-<已发布revision_id>'
$env:AGENT_TEST_LOCAL_GRAPH = '1'
python -m pytest Agent/tests/integration/test_local_knowledge_quality.py -q -o log_cli=true --log-cli-level=INFO
```

语料探针从在线配置读取本地 BGE 与索引路径，不创建 collection、不导入或发布。记录分组 Recall@5 和域外空召回。图谱探针读取维护配置，在必定回滚的事务中使用合成节点，验证清理范围、人工/历史关系保留及老师引用不抹除简介。

这是本地小样本回归基准，不代表广泛问答准确率。更换嵌入模型、语料或切块策略后须重评阈值。发布元数据与索引对账另用 `sync_heritage_corpus evaluate`。

## 网站与真实模型

前端离线测试见 [frontend/tests](../../frontend/tests/README.md)。浏览器旅程显式启用 `HERITAGE_E2E_BROWSER=1` 并使用隔离数据。收费模型探针按 evaluation 模块的帮助及许可执行，默认不启动。

身份接口的隔离测试见 [Django 测试](../../backend/README.md#测试)。
