# Agent 测试

在 Git 根目录、已安装项目依赖的 Python 环境执行。本机完整回归使用 Conda `langchain_v1`；个人环境绝对路径不写入项目配置。

## 默认回归

```powershell
python -m pytest Agent/tests/unit Agent/tests/component Agent/tests/api Agent/tests/contract -q --tb=short -o log_cli=false
python -m pytest Agent/tests --collect-only -q
```

默认门使用替身或临时存储，不调用收费模型或写真实业务库。部分 BGE 测试需要本地模型，跳过原因以实际输出为准。契约测试通过不代表外部服务、真实模型规划质量或跨存储恢复全部验收。

```powershell
python -m pytest Agent/tests/contract/test_heritage_tools.py Agent/tests/contract/test_heritage_query_source.py Agent/tests/contract/test_graph_current_reconciliation.py -q
```

两个 `heritage_*` 文件承接图谱项目查询与事实读取，历史证据兼容与在线工具注册分别验证。

## 测试分层

| 目录 | 范围 |
| --- | --- |
| `unit` | 纯函数与局部规则 |
| `component` | 注入依赖的组件协作 |
| `api` | HTTP/SSE、身份与组合根接缝 |
| `contract` | 工具、领域、恢复、来源和错误边界 |
| `integration` | 隔离 MySQL，或另行 opt-in 的本地知识探针 |
| `e2e` | 显式启用的浏览器旅程 |
| `evaluation` | 质量评估和明确 opt-in 的真实供应方探针 |
| `fixtures` | 合成数据、固定题集与进程 worker |

遵守[测试结构规范](../docs/v1.0/05-正式规格/测试结构规范.md)。行为变更需更新对应断言；失败要定位原因，不能通过删除断言或跳过测试掩盖。迁移须满足等价覆盖、可收集、实际运行和记录四项条件。

## MySQL 集成

只接受显式隔离实例，不读取开发库配置。通过 `scripts/harness_test_mysql.py start --help` 查看创建命令，使用新实例目录，再运行：

```powershell
python -m pytest Agent/tests/integration --db-env-file <独立目录/test.env> -q -o log_cli=false
```

fixture 在迁移或写入前核对 server_uuid、专用 marker 与库名。不可把 `Agent/.env` 用作测试配置；停止实例后保留数据供回查。

## 本地知识质量

[46 条固定题集](fixtures/knowledge/retrieval_cases.json)覆盖项目名、术语、别名、改写与域外负例。先用维护命令 status 核对发布 revision，再显式选择已有 collection：

```powershell
$env:AGENT_TEST_KNOWLEDGE_COLLECTION = 'kb-<已发布revision_id>'
$env:AGENT_TEST_LOCAL_GRAPH = '1'
python -m pytest Agent/tests/integration/test_local_knowledge_quality.py -q -o log_cli=true --log-cli-level=INFO
```

语料探针从在线配置读取本地 BGE 与索引路径，不创建 collection、不导入或发布。记录分组 Recall@5 和域外空召回。本轮校准门：项目名 32/32、别名 1/1、术语 1/1、域外空召回 8/8；改写单列为 3/4。图谱探针读取维护配置，在必定回滚的事务中使用合成节点，验证清理范围、人工/历史关系保留及老师引用不抹除简介。

这是本地小样本回归基准，不代表广泛问答准确率。更换嵌入模型、语料或切块策略后须重评阈值。发布元数据与索引对账另用 `sync_heritage_corpus evaluate`。

## 网站与真实模型

前端离线测试见 [frontend/tests](../../frontend/tests/README.md)。浏览器旅程显式启用 `HERITAGE_E2E_BROWSER=1` 并使用隔离数据。收费模型探针按 evaluation 模块的帮助及许可执行，默认不启动。

Django 身份 endpoint 使用测试配置，从 `backend/` 运行：

```powershell
$env:DJANGO_SETTINGS_MODULE='heritage_project.test_settings'
python manage.py test heritage_api.tests
```

实际结果和未覆盖范围写入对应[实施记录](../docs/v1.0/06-实施执行/)。[测试现状盘点](../docs/v1.0/01-基线/测试现状盘点.md)保留历史基线。
