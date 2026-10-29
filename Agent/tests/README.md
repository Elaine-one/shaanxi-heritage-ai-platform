# Agent 测试说明

> 2026-10-27 D-38：新增`integration/test_mysql_thread_deletion_sse.py`、`contract/test_thread_deletion_site.py`并扩展协调器/删除集成，覆盖已建立SSE逐条撤销（含真实uvicorn HTTP+屏障）、报告依赖与列表返回、台账当前/历史/累计、SQLite未知计数、事件/草稿/计划/墓碑栅栏。红灯与变异证据见[对抗记录](../docs/v1.0/06-实施执行/Thread删除对抗修复-实施记录.md)。

> 2026-10-27 D-37：新增`contract/test_thread_deletion_coordinator.py`、`api/test_thread_delete_api.py`、`integration/test_mysql_thread_deletion.py`及`fixtures/thread_deletion_worker.py`，覆盖撤销/相位/幂等、owner清理与报告/费用保留、真实模型在途与撤销/站点两个独立进程强杀、旧已删Thread；v29仅在隔离库。失败与门禁见[删除记录](../docs/v1.0/06-实施执行/Thread删除owner协调-实施记录.md)。

> 2026-10-27 D-36：新增`contract/test_run_retirement_adversarial.py`并扩展集成/API/站点测试，覆盖删除前重试重核完整证明与绑定匹配、checkpoint execution_scope 缺失/畸形/错配、台账与标记篡改、删除后部分现场/无标记、错误阶段真实性、报告 open 超出有界窗口；真实 MySQL+SQLite+独立进程中断验证。红灯首跑16失败保留于`logs/harness-retirement-adversarial-red-r1.log`，详见[二次审核记录](../docs/v1.0/06-实施执行/Harness恢复现场退休-二次审核-实施记录.md)。

> 2026-10-27 D-35：新增`contract/test_run_retirement.py`、`contract/test_retirement_site.py`、`api/test_run_retirement_api.py`、`integration/test_mysql_run_retirement.py`及`fixtures/retirement_worker.py`，覆盖资格拒绝、全范围正文校验、公开输出/完成回执/报告结算、并发与幂等、两个真实进程强杀重启、同SQLite文件其他Run保留；v28仅在隔离库。失败与门禁见[退休记录](../docs/v1.0/06-实施执行/Harness恢复现场退休-实施记录.md)。

> 2026-10-26 D-34：新增`contract/test_execution_archive.py`和`integration/test_mysql_execution_archive.py`，覆盖独立归档、最终响应、前缀/链、费用/时限、权限/回滚、文件删除后原文及两个阶段强杀恢复。共享worker保持旧默认，fixture精确清理新增表；最终须同时核验[本批清理及账本证据](../docs/v1.0/06-实施执行/Harness原生执行归档-实施记录.md)。模型全部为合成替身，v27仅在隔离库应用。

> 2026-10-26 D-33：新增`contract/test_completion_projection.py`和`integration/test_mysql_completion_projection.py`，覆盖完成回执、安全校验、原状态及费用不回退、两个实际进程强杀、owner HTTP/SSE、并发去重和历史NULL兼容；worker禁止模型调用。默认3191/2，完整门禁与独立保留证据见[本批记录](../docs/v1.0/06-实施执行/Harness完成事件恢复-实施记录.md)。只在明确隔离实例迁移到v26，不以该门替代真实报告验收。

> 2026-10-26 D-31/32：`contract/test_execution_stages.py`、`integration/test_mysql_stage_recovery.py`及独立worker覆盖模型/上下文阶段提交、6类真实进程中断、原费用与终态投影。`contract/test_thinking_controls.py`覆盖三态请求/流式/展示边界；显式真实协议探针为`python -m Agent.tests.evaluation.harness_thinking_live --execute`，须配置r2隔离env，按原Run账本计费。最终默认3176/2，集成255/8、浏览器8、Node48来自D-31实跑。分别见[阶段记录](../docs/v1.0/06-实施执行/Harness执行阶段对账-实施记录.md)及[思考记录](../docs/v1.0/06-实施执行/Harness模型思考控制-实施记录.md)。

> 2026-10-26 D-30：新增contract/test_tool_outcome_reconciliation.py和integration/test_mysql_report_reconciliation.py，覆盖服务端显式结果证明、当前权限/租约、提交后真实进程强杀、原报告/费用、遗漏事件恢复及未知写入停止；journal契约另有Windows长锁路径反例。当前门3150/2、249/8、Node48、浏览器8，零真实模型调用。命令/失败与保留证据见[本批记录](../docs/v1.0/06-实施执行/Harness能力结果核对-实施记录.md)，不代替真实业务验收。

> C58 新增 `contract/test_web_research_tools.py`：Bing Lite 固定端点与解析、网页 HTTPS/DNS/重定向边界、正文脚本与导航剔除；开发组合根目录/执行器同源注册由 `test_dev_server.py::TestDevHeritageReadToolsWiring::test_composition_registers_read_tools_in_catalog_and_executor` 验证。全程 mock 网络；不等于真实 Bing 可用性或生产 SSRF 隔离验收。

> C57 新增 `contract/test_knowledge_asset_tools.py`：覆盖 Neo4j 固定只读查询/参数化/安全失败、RAG evidence 与 Thread 绑定、派生图谱同步不清空。应运行该目标文件与 `api/test_dev_server.py`；真实 Neo4j/MySQL 未连接时不构成生产数据端到端验证。

> C59 扩展上述测试：新版图谱维护 writer 不再依赖旧 `KnowledgeGraph` 门面；离线覆盖重复 MERGE、无删除/无 NEAR 重建、失败可见与旧门面 import 守卫。定向门 7 passed；传承人文本解析只做 3 个代表样例差分，真实 Neo4j、全量历史文本等价与数据恢复未验证。详见[批次记录](../docs/v1.0/06-实施执行/batches/B07-C59-图谱同步写入器解耦.md)。

> C60 扩展 `contract/test_knowledge_asset_tools.py`，验证新版朝代/传承人纯函数及三个维护脚本的抽取路径；`--import` 和直接导入脚本仍保留旧 Neo4j 写门面。定向文件 8 passed；不代表旧包已无消费者。详见[批次记录](../docs/v1.0/06-实施执行/batches/B07-C60-维护脚本文本抽取迁移.md)。

> C53：新增 `contract/test_working_activity_research.py` 覆盖 v8 通用活动、当前候选局部日编辑/CAS/他日保留、报告叙述失效、跨 Run 研究读取与 owner 隔离、研究写失败反馈和 MySQL store cursor/pool 替身；`api/test_dev_server.py` 锁定研究/编辑工具同时进入 canonical dev catalog/ToolExecutor 并实际调用 reader；`contract/test_persistence_schema.py` 断言 v10 schema 合约，不执行数据库 DDL。当前开发阶段旧 v1–v7 payload 显式拒绝，不改写/清理本地数据。邻接门 354 passed in 44.04s（完整命令及限制见 [B07-C53 批次记录](../docs/v1.0/06-实施执行/batches/B07-C53-跨Run研究与局部通用活动.md)）。

> C52：新增 `contract/test_tool_conversation_history.py`，覆盖三轮工具研究、调用/结果配对、失败/取消、交错 interaction、旧 checkpoint 兼容、SQLite 恢复及同 Thread 新 Run 隔离。定向门 **187 passed**；后续回归分项和未覆盖范围见 [批次记录](../docs/v1.0/06-实施执行/batches/B07-C52-同Run工具对话历史连续性.md)。

> C51：新增 contract/test_model_day_planner.py，覆盖真实生产接线、模型分日权、测距反馈、失败保留原版本与有界格式修复。实际通过门及既有17项失败基线说明见 [批次记录](../docs/v1.0/06-实施执行/batches/B07-C51-模型分日决策与累计预算调整.md)。

> C50：新增 api/test_report_workflow.py、integration/test_report_workflow_mysql.py 与 e2e/test_report_workflow_surface.py。后者命令 `HERITAGE_E2E_BROWSER=1 python -m pytest Agent/tests/e2e/test_report_workflow_surface.py -q`，仅真实浏览器面板与隔离回调，零网络/数据库，不代替真实模型旅程；MySQL 测试沿用授权库和定向清理。实际门结果见 [批次记录](../docs/v1.0/06-实施执行/batches/B07-C50-工作稿制作攻略预览与一次保存.md)。

> C49：`contract/test_working_itinerary.py` 13 项覆盖同一聊天 Run 的工作稿计算、阻断后再次试排、版本 CAS、取消、主线保护与历史保留；最终邻接门 169 passed。中间树全量门 81 failed/3012 passed/2 skipped，最终树未重跑全量，不声称整链通过。见 [批次记录](../docs/v1.0/06-实施执行/batches/B07-C49-对话内行程工作稿与实时快照.md)。

> C48：`test_travel_advisor_prompt.py` 验证普通咨询、天气证据与留白建议；`test_live_travel_advisor.py` 默认跳过，显式 `HERITAGE_LIVE_ADVISOR_SMOKE=1` 才用实际 LLM_* 请求模型（合成天气、零业务数据库）。见[批次记录](../docs/v1.0/06-实施执行/batches/B07-C48-旅行顾问提示词与天气留白修正.md)。

> C47：旅行只读工具覆盖天气日期、路线解析、搜索限量、歧义与取消；攻略测试验证共享天气工具进入真实受控循环并按 tool_call_id 回填。见[批次记录](../docs/v1.0/06-实施执行/batches/B07-C47-旅行工具能力恢复与全面修正清单.md)。不等于真实模型整链验收。

> C43：跨省起点、行政区落点、项目交互卡与空候选修正；定向 contract 225 passed、API 457 passed。完整默认门/浏览器 E2E 未运行，见[批次记录](../docs/v1.0/06-实施执行/batches/B07-C43-跨省出发地与非遗项目交互选择修正.md)。

> C39：新增 test_planning_agent_state.py 与 test_agent_interaction_view.py 的行为反例；前端固定问卷及 proposals 接管断言按新规格替换。浏览器 E2E 同时覆盖两入口 ask_user 与显式生成/接受/最终保存。详见[实施记录](../docs/v1.0/06-实施执行/batches/B07-C39-对话优先与权威规划状态修正.md)；不要运行 evaluation 作为 canonical 回归门。

## 当前状态

测试源码已按首批层级归位。当前使用 pytest 作为统一入口，Conda `langchain_v1` 是已验证可完整收集的本机环境。

```text
Agent/tests/
├── conftest.py       # 现有共享 fixture；后续按层级拆分
├── unit/             # 无外部服务的纯逻辑测试
├── component/        # Agent、Context、Memory、Service 等组件测试
├── api/              # FastAPI 路由、认证、SSE 测试
├── contract/         # v1.0 稳定契约测试（B01 起建立：core.contracts schema/事件/错误/限制）
├── integration/      # 真实外部服务测试（B07-C2 起：MySQL 集成，显式 marker 门控）
└── evaluation/       # 离线评估与维护类测试
```

`contract/` 自 B01 起承载 `Agent/core/contracts` 的 schema、事件、错误与配置限制契约测试；B02 起新增 `Agent/threads` 的 Thread/Transcript/Recovery State 契约与删除语义测试；B03 起新增 `Agent/runtime` 的 Harness/执行循环/工具生命周期/并发守卫契约测试（使用 fake model/tool）；B04 起新增 `Agent/knowledge`/`Agent/personalization`/`Agent/observability`/`Agent/context/v1_context.py`/`Agent/prompts/skills_v1.py` 的 Context Assembly、知识 evidence 与降级、Skill discovery、用户记忆 provenance、依赖注入不可变与旧业务隔离契约测试；B05 起新增 `Agent/domain` 的 Plan/Revision 状态机与乐观并发、Artifact 绑定不可变 Revision 与幂等去重的契约测试；B06 起新增 `Agent/api_v1` 的 canonical API 契约、统一错误 HTTP 映射、Runtime Event→SSE（Last-Event-ID 续传）与 legacy adapter 边界测试（均不触碰真实外部服务，使用 FastAPI TestClient/ASGI）；B07-C1 起新增 canonical 认证/CSRF 契约测试（`api/test_canonical_auth_csrf.py`，身份经注入 `api/_identity_stub.py` 的显式测试替身）、生产 provider 转发/映射测试（`api/test_django_identity_provider.py`，httpx MockTransport，不连真实 Django）与 Django 内部验证 endpoint 测试（位于 `backend/heritage_api/tests/`，用 Django test runner 运行，见下）。

B07-C2 起：`integration/` 目录建立，承载真实 MySQL 集成测试（`test_mysql_bootstrap.py` 授权库幂等 bootstrap 与业务库零触碰证据、`test_mysql_persistence.py` 六类 owner store roundtrip 与语义反例）；`contract/` 新增持久化配置与 schema 契约测试（`contract/test_persistence_config.py`、`contract/test_persistence_schema.py`，FakePool 不连 MySQL）。**集成测试门控**：仅当 `AGENT_DB_*` 环境变量齐备且库名精确为 `heritage_agent_v1` 时运行（测试目录内另有显式 opt-in 的 env 文件装载，见 `tests/integration/conftest.py`；支持 `--db-env-file` 选项或 `AGENT_DB_ENV_FILE` 变量指向 dotenv 文件）；缺省时 integration 目录整体 skip，**默认回归门不依赖 MySQL**。集成测试内部边界固化：启动前断言连接库名精确匹配授权库；每测试用独立随机 ID 天然隔离；结束定向 DELETE 本测试数据；绝不 TRUNCATE/DROP/ALTER schema；不读写业务库。

2026-09-03（持久化 Harness 真正接线修正批次）新增：`contract/test_persistent_harness.py` 24 项（fake RunLifecycleStore 全语义：store 协议/生命周期/跨实例守卫与重建/pending interaction/cancel/孤儿策略/定向清理）与 `integration/test_mysql_persistent_harness.py` 14 项（真实 MySQL：RunStore 语义、组合根重建读回、跨实例 THREAD_BUSY/resume、v3 `runs` 表 schema/幂等）。同日第二修正批次（跨实例取消传播）再增契约 5 项与集成 3 项（双取消窗口 + 并发守卫反例）。durability 口径见下"当前验证记录"。

B07-C19 起：**默认回归门口径稳定为显式四目录**（`unit` + `component` + `api` + `contract`，不含 `integration`、不含 `evaluation`），此后各批只做增量、不再改口径。契约层在此之后新增三类表面（均为**静态断言，不启动浏览器、不连外部服务**）：①**前端表面契约**（`contract/test_frontend_planning_surface.py`、`contract/test_frontend_rendering_safety.py`——断言前端 JS/HTML 的关键结构、字面量一致性与渲染安全约束，B07-C10.2 起建立、C19/C31/C32 持续扩展）；②**工具面契约**（`contract/test_agent_tools.py`、`contract/test_planning_interaction.py`，B07-C22 起）；③**执行层契约**（`contract/test_langgraph_loop.py`，B07-C23 起）。B07-C10.2 起另建 `e2e/` 目录承载**真实浏览器旅程**（`HERITAGE_E2E_BROWSER=1` 显式 opt-in，未设置时整体 skip，默认回归门不依赖浏览器/下载/外部网络）。

B07-C20–C36 新增的契约文件（按批次）：C20/C21 扩展 `contract/test_report_renderer.py` 与候选 payload v4/v5 兼容读取；C33 新增 `contract/test_heritage_query_source.py`、`contract/test_heritage_tools.py`（模型侧只读查询面）；C34 新增 `contract/test_travel_distance_poi_contracts.py`（真实路网测距与 POI 检索两条独立协议）；C35 新增 `contract/test_amap_mcp_client.py`、`contract/test_amap_mcp_adapter.py`（高德 MCP 客户端与适配器）；C36 新增 `contract/test_travel_local_assembly.py`（**`local_assembly` 此前零覆盖，本批首补**）。C34–C36 这批测试**全部离线**：三个 MySQL 事实源与高德 adapter 均为**惰性构造**（构造期零连接、零网络），`env` 显式注入故**不读任何 dotenv 文件**。

## 运行方式

会话生命周期定向门：`python -m pytest Agent/tests/contract/test_conversation_context.py -q`；隔离存储门：`python -m pytest Agent/tests/integration/test_mysql_conversation_context.py --db-env-file <隔离实例/test.env> -q`。长会话真实模型探针：显式设置 `AGENT_E2E_DB_ENV_FILE` 与供应方窗口后运行 `python -m Agent.tests.evaluation.harness_context_live --execute`，每次只启动一个收费 Run；使用 `--restore <上一份证据.json>` 在新进程验证恢复。默认不调用模型，证据保留在 logs；不得与隔离集成/E2E 同时运行。该探针验证历史约束回忆，不等于报告生成验收。

C71 起 MySQL 集成测试只接受显式隔离实例，已移除 `.db_env_file` 自动读取开发配置。用 `scripts/harness_test_mysql.py start --root <新的独立目录> --mysqld <已安装的 mysqld> --port 33307` 建立独立本机实例；脚本不读取开发凭据、不复用旧目录、不自动删除数据。运行 `python -m pytest Agent/tests/integration --db-env-file <该目录/test.env> -q -o log_cli=false`。session fixture 在任何模块迁移/写入前，以只读方式核对 server_uuid、专用 marker 和库名，缺少或不匹配则拒绝。结束后用同脚本 `stop --root <该目录>`，校验实例身份后关闭，保留数据供回查。不得把 Agent/.env 用作测试配置。

搜索链路诊断：从 Git 根运行 `python -m scripts.harness_search_diagnostic`；只访问三个公开查询，记录发送查询、响应页标题/搜索框、结果和响应 hash，不记录代理配置、请求头或密钥。质量冻结样本及 live 额度见 `Agent/tests/fixtures/c71_quality_readme.md`。

从项目 Git 根目录执行：

```powershell
python -m pytest --collect-only -q
python -m pytest -q
python -m pytest Agent/tests/unit -q
python -m pytest Agent/tests/component -q
python -m pytest Agent/tests/api -q
python -m pytest Agent/tests/evaluation -q
```

B07-C1 新增的 Django 内部验证 endpoint 测试从 `backend/` 目录用 Django test runner 运行（sqlite 内存库，不连 MySQL/Redis；bash 示例）：

```bash
cd backend && DJANGO_SETTINGS_MODULE=heritage_project.test_settings python manage.py test heritage_api.tests
```

本机优先激活 `langchain_v1` 环境后运行；不要把个人 Conda 的绝对路径写入脚本或配置。外部服务测试形成后，使用显式 marker：

```powershell
python -m pytest -m integration -q
python -m pytest -m evaluation -q
```

当前验证记录（2026-08-29，Conda `langchain_v1` / Python 3.11.14，隔离修复后，详见[测试现状盘点](../docs/v1.0/01-基线/测试现状盘点.md)“第 2 轮实测”）：

- `--collect-only`：593 项完整收集，无 collection error。
- `unit`：32 通过。
- `component`：367 通过、1 跳过（修复前 3 个 Redis 单例隔离失败已消除）。
- `api`：24 通过（2 个过时 xfail 已移除；此前合并运行时 lifespan 触达真实 Redis 的 24 个 ERROR 已通过使用点 patch 消除）。
- 默认快速回归门 `unit + component + api`：**423 通过、1 跳过，0 失败、0 错误、0 xfail/xpass**；运行前后 `Agent/data/chromadb` mtime 无变化（未触达真实向量库）。
- `evaluation`：169 项，未在默认回归门中执行。

当前验证记录（2026-09-02，B07-C1 认证接线批次 + 同日安全缺陷修正，Conda `langchain_v1`）：

- `pytest Agent/tests --collect-only -q`：**1057 项**完整收集，无 collection error（初版 1032 → 修正后 1057）。
- 默认快速回归门 `unit + component + api + contract`：**887 通过、1 跳过，0 失败**（199.84s；unit 32 + component 367 + api 144 + contract 344；1 skip 为既有 `RUN_INTEGRATION_TESTS` 门）；分项独立复核 contract 344。
- B07-C1 新增：`api/test_canonical_auth_csrf.py` 47 项、`api/test_django_identity_provider.py` 33 项（httpx MockTransport，不连真实 Django）；适配 `api/test_canonical_api.py`（25 项）、`api/test_canonical_sse.py`（15 项）至 `/api/v1` + Session/CSRF 契约；契约层新增 §8.1 三码映射镜像测试。安全修正要点：认证顺序为 session 判定一律先于 CSRF（无效 session 一律 401）；provider 转发白名单为 `Cookie`/`X-CSRFToken`/`Origin`/`Referer` 四头；`Origin` 缺失时 Django 侧复用 `CsrfViewMiddleware._check_referer` 校验 Referer（http hop 与 secure hop 语义一致）。
- Django 内部验证 endpoint 测试（`backend/heritage_api/tests/`，Django test runner + `heritage_project.test_settings` sqlite 内存库）：**19 通过**。
- 运行前后 `Agent/data/chromadb`：`chroma.sqlite3` mtime/大小、目录文件数与总大小完全一致（未触碰）。
- 详见[B07-C1 批次文件](../docs/v1.0/06-实施执行/batches/B07-C1-canonical认证接线与api_v1前缀.md)（实施记录含"安全缺陷修正"小节）。

当前验证记录（2026-09-02，B07-C2 canonical 持久化批次 + 同日迁移链 v2 正式化修正，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**932 通过、1 跳过（既有 `RUN_INTEGRATION_TESTS` 门），0 失败**（197.78s；基线 887 + B07-C2 契约 29 + 迁移链正式化修正新增契约 16）。
- B07-C2 契约测试（默认门内，不连 MySQL）：`contract/test_persistence_config.py` 12 项、`contract/test_persistence_schema.py` 28 项（FakePool；含前向安全分层、受控 ADD COLUMN 反例、v1 原始语义锁定、v2 加列语句、四类迁移路径、guard 当前库限定）、`contract/test_persistence_composition.py` 11 项（fail-closed、close 委托、recovery_store 所有权边界、生产 store 无 clear 契约）。
- **MySQL 集成门**（显式运行，`pytest Agent/tests/integration -q`）：**40 通过**（`test_mysql_bootstrap.py` 2 项：授权库幂等 bootstrap + 业务库零触碰；`test_mysql_persistence.py` 38 项：连接库名安全断言、六 owner roundtrip/语义反例、SQL 注入反例、MemoryRecoveryStore 接缝、CanonicalDeps 可注入、定向清理、真实库迁移链断言（版本账目 [1,2]、created_at 列在位、重复迁移零语句、created_at 精确往返））。缺 `AGENT_DB_*` 时整体 skip，默认回归门不依赖 MySQL。
- **迁移链修正要点**：v1 恢复原始语义（transcript_messages 建表不含 created_at），created_at 补列由 v2 受限非破坏性迁移承担（`ALTER TABLE transcript_messages ADD COLUMN created_at VARCHAR(64) NULL AFTER provenance`）；前向安全分层（仅建表类 / 受限加列类）；列 guard 兼容"已补列旧库"（跳过语句、如实落账）；授权库 `schema_migrations` 已正式落账 [1, 2]。生产 store 移除全表 `clear()` 方法（保留按 Thread 定向删除）；组合根新增 `recovery_store` 所有权边界。实施记录如实承认此前"手工补列 + 改写 v1 定义"不是正式迁移链。
- **组合根接线（同日续跑）**：新增 `contract/test_canonical_composition.py` 8 项（`build_canonical_deps_from_env` fail-closed、harness/identity_provider 必填关键字契约、装配形状、依赖边界静态断言）+ 集成 `TestCanonicalCompositionRebuild` 1 项（进程 A 写入 → 关闭连接池 → 进程 B 全新装配读回：Thread/Transcript/Event replay/Recovery checkpoint 全一致）；`api_v1/deps.py` 注解改为协议类型（运行时 duck-typing 不变），api 层 144 项零回归。Run 生命周期仍为进程内状态，未实现 LangGraph durable interrupt 恢复。接线后全量默认回归门 **940 通过、1 跳过、0 失败**（188.73s）。
- **业务库零触碰**：bootstrap 输出建库前后业务库表数一致；集成套件对 `heritage_db` 仅做 information_schema 只读计数断言。
- **Chroma 持久库零触碰**：回归门运行前后 `Agent/data/chromadb` 22 个文件路径/mtime/大小指纹 md5 完全一致（`e2cd9956b801c4e74826e49b62e7240c`），总大小不变。
- 实施细节、两轮自治核验与迁移链 v2 正式化修正记录见[B07-C2 批次文件](../docs/v1.0/06-实施执行/batches/B07-C2-canonical持久化与生产组合根.md)（实施记录含 schema 交付前修正（历史，已更正）与迁移链 v2 正式化小节）。

当前验证记录（2026-09-03，B07-C2 持久化 Harness 真正接线修正批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**966 通过、1 跳过（既有 `RUN_INTEGRATION_TESTS` 门），0 失败**（191.86s；unit 32 + component 367 + api 144 + contract 423）；另独立复跑 966/1/0（200.57s）作 Chroma 指纹对照。
- **MySQL 集成门**（`pytest Agent/tests/integration -q`）：**55 通过**——新增 `test_mysql_persistent_harness.py` 14 项（RunStore 语义 9、组合根重建读回 1、跨实例 THREAD_BUSY/resume 与孤儿策略 2、v3 真实库 schema/幂等 2）；`test_mysql_persistence.py` 40 项（get 单参形状适配）；bootstrap 1 项。
- **新增契约**：`contract/test_persistent_harness.py` 24 项全绿（fake store，不连 MySQL）。
- **durability 口径（不得混写）**：①"重建后可读取状态"已实现并经真实 MySQL 验证（进程 A 执行 Run→关闭→进程 B 全新组合根装配→经真实 Harness 路径读回 Run/Event replay/Recovery/Transcript）；②"跨进程继续执行"未实现（执行中 Run 仍是进程内 asyncio Task，重启后部署方显式调用 `fail_orphaned_executing_runs` 落安全终态）；③"LangGraph durable interrupt 恢复"未实现。
- **Chroma 持久库零触碰**：回归门运行前后 `Agent/data/chromadb` 22 文件 SHA256 组合指纹完全一致（`62b1846e0457a8a12ad7a8fdc245a79a322596d6259c8cc5648e0c8711b0edd3`，2026-09-03 实测）。
- 实施细节见[B07-C2 批次文件](../docs/v1.0/06-实施执行/batches/B07-C2-canonical持久化与生产组合根.md)实施记录"持久化 Harness 真正接线"小节。

当前验证记录（2026-09-03，B07-C2 跨实例取消传播第二修正批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**971 通过、1 跳过（既有 `RUN_INTEGRATION_TESTS` 门），0 失败**（246.30s；原 966 + 新 5 契约）。
- **MySQL 集成门**（`pytest Agent/tests/integration -q -o log_cli=false`）：**58 通过**（原 55 + 新 3）。
- **新增契约（5）**：`contract/test_persistent_harness.py` 29 项——跨实例执行中取消经持久化 owner 感知（不消费成功响应/无 DONE/无 assistant Transcript/ERROR(run_cancelled) 审计）、取消检查失败不静默（落 FAILED + ERROR 审计）×2、cancel expected 漂移重读重试、重试耗尽显式抛错。
- **新增集成（3）**：`integration/test_mysql_persistent_harness.py` 17 项——模型返回窗口与工具 await 返回窗口的跨实例取消（真实 MySQL，事件序列精确固化：工具窗口为 TOOL_CALL→TOOL_RESULT→ERROR，无成功语义）；双组合根并发 `start_run` 单胜者（3 轮 barrier 重叠竞争，败者稳定 `THREAD_BUSY`，InnoDB 1213 死锁由 store 有界重试收敛，窗口内同 Thread 恰一个 nonterminal Run）。
- **取消边界如实声明**：真实长模型/工具调用只能在既有检查点后停止；守卫释放以 Run 行 terminal 为准（不以原执行实例 task 收敛为准，遗留 task 收敛无污染已固化）。**更正（第三修正批次追记）：上句"守卫释放以 Run 行 terminal 为准"是该批次留下的缺陷（terminal 提前释放执行占用），已由第三批次执行租约修复，见下方记录。**
- **Chroma 持久库零触碰**：回归门运行前后 `Agent/data/chromadb` 22 文件 SHA256 组合指纹完全一致（`03429cdf3b021639fe63f8a02414434c7531905ef00c8c73b00a020bd2882934`，2026-09-03 第二批次实测）。
- 实施细节见[B07-C2 批次文件](../docs/v1.0/06-实施执行/batches/B07-C2-canonical持久化与生产组合根.md)实施记录"跨实例取消传播与并发守卫验证"小节。

当前验证记录（2026-09-03，B07-C2 执行租约第三修正批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**981 通过、1 跳过（既有 `RUN_INTEGRATION_TESTS` 门），0 失败**（243.67s；本批新增契约 9 项，另 1 项与上批记录累计口径的偏差已在批次文件如实记录）。
- **MySQL 集成门**（`pytest Agent/tests/integration -q -o log_cli=false`）：**64 通过**（原 58 + 新 6）。
- **新增契约（9）**：`contract/test_persistent_harness.py` 37 项（+8：store 级租约守卫谓词/持有者 CAS 释放/acquire_resume 原子准入/孤儿清租约，harness 级取消后租约保持至 task 收敛/waiting 停放释放与 resume 重取/创建窗口取消释放/孤儿回收清残留）；`contract/test_persistence_schema.py` 27 项（+1：v4 受限加列精确断言；迁移路径全面更新至 v4——新库全量、历史 v1、已补列、[1,2]→[3,4]、[1,2,3]→[4]、幂等重跑、guard 当前库限定）。
- **新增集成（6）**：`integration/test_mysql_persistent_harness.py` 23 项（+6）——跨实例取消后守卫保持（模型窗口与工具窗口，真实 MySQL：B 取消后行租约非空、新 Run `THREAD_BUSY(active_run_id=A)`、A 收敛清租约后新 Run COMPLETED 且 Transcript user/user/assistant、旧 Run 保持 CANCELLED）；并发竞争强化（窗口内持租约行恰 1、终态后 0、随后同 Thread 立即启新 Run 成功）；孤儿租约回收（非显式时守卫保持、显式回收 running→FAILED+清租约/completed 只清租约/waiting 不误伤仍占用、回收后可启新 Run）。
- **语义要点**：执行租约 `runs.execution_token`（v4 迁移）与 Run 业务状态不同维度；守卫 = nonterminal 状态或租约非空；取消不释放他人租约；持有者唯一释放点为执行 task `finally`（CAS 防 ABA）；`InMemoryHeritageHarness` 未动。
- **Chroma 持久库零触碰**：回归门运行前后 `Agent/data/chromadb` 22 文件 SHA256 组合指纹一致（`03429cdf3b021639fe63f8a02414434c7531905ef00c8c73b00a020bd2882934`，2026-09-03 第三批次实测；与上批终态同值）。
- 实施细节见[B07-C2 批次文件](../docs/v1.0/06-实施执行/batches/B07-C2-canonical持久化与生产组合根.md)实施记录"执行租约与孤儿占用回收（第三修正批次）"小节（含对第二批次"守卫提前释放"缺陷的更正）。

当前验证记录（2026-09-03，B07-C3 canonical API 完整度与健康检查批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**1014 通过、1 跳过（既有 `RUN_INTEGRATION_TESTS` 门），0 失败**（216.00s；基线 981 + 本批新增 api 28 + contract 5 = 1014，账目吻合）。
- **新增 api（28）**：`api/test_canonical_api.py` 53 项（25 → 53）——`TestThreadList` 4（列表仅本人/空/401/actor header 422）、`TestTranscriptEndpoint` 9（有序完整/owner 隔离/404/空/三页 cursor 分页/`after` 越界/`limit` 校验/provenance 无损）、`TestRevisionDetail` 4（成功/plan 不匹配 404 不泄露归属/跨 owner 403/404）、`TestHealthProbes` 11（live 匿名/ready 空_checks_如实与 503 语义/抛异常与非法返回值不 500/diagnostics 401 与 422/内容脱敏/HTTP 200 + `status=not_ready`）。
- **新增 contract（5）**：`contract/test_persistence_composition.py` 14 项（+4：`TestMySqlReadinessProbe` FakePool 三态——健康/空迁移账本 not_ready/连接异常固定 safe 文本异常不透传/detail 无连接串形态）；`contract/test_canonical_composition.py` 9 项（+1：env 组合根恰注入 1 个 `MySqlReadinessProbe` 且与 pool 接通）。
- **新增集成（3）**：`integration/test_mysql_persistent_harness.py` 26 项（+3：`TestMySqlReadinessProbeIntegration`——真实授权库 probe healthy 反映迁移账本 [1,2,3,4]、persistent 组合根注入、pool 关闭后自兜底 not_ready 不抛异常）。
- **实现侧**：canonical 14 → 20 端点（+6：GET /threads、GET /threads/{id}/transcript、GET /plans/{id}/revisions/{rid}、health×3；6 个新增端点均为 GET 只读/健康探针）；`api_v1/health.py` 新建（exposure policy 集中记录：live/ready 匿名、diagnostics `require_actor`、探针响应为运维专用 JSON 不用 HarnessError payload、detail 仅固定 safe 文本）；`ProbeOutcome` 值对象入 `core/contracts`；`MySqlReadinessProbe` structural typing（不 import api_v1）；`CanonicalDeps` 加 `readiness_probes` 字段（默认空，向后兼容）。§9 其余 4 端点排除未实现（DELETE /threads、personalization×2、artifact content，理由见批次文件 §3.4）。
- **Chroma 持久库零触碰**：回归门后与集成门后两次采样一致——22 文件、总大小 15,632,462 B（与历史基线一致）、SHA256 组合指纹 `8c1f718cdc8a138f956e9c45a5494059f7baacb1fd1755c9a7d1ba458cd94d34`（本批固定拼接算法，哈希串与历史记录不可直比，以文件数与总大小为准）。
- 实施细节见[B07-C3 批次文件](../docs/v1.0/06-实施执行/batches/B07-C3-canonicalAPI完整度与健康检查.md)。

当前验证记录（2026-09-03，B07-C3.2 夜间自治工程闭环批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**1125 通过、1 跳过（既有门），0 失败**（B07-C3.1 基线 1091 + 本段净增 34 = A cursor 时区规范化 8（`test_thread_cursor.py` `TestCursorTimeNormalization` 5 项（参数化前函数计数；collect 展开后该文件 20 → 25）+ `test_thread_pagination.py` 非 UTC offset 对拍 3）+ B RequestValidationError 统一 422 1（`test_canonical_api.py` 69 → 70）+ E 接缝测试 24（`test_observability_seam.py` 10（含 `LOG_LEVELS` 词表参数化展开）+ `test_dev_server.py` 9 + `test_openapi_error_docs.py` 5）+ D 选择语义对齐 1（`test_persistent_harness.py` 40 → 41），账目吻合；四目录 collect 实测 1126）。
- **MySQL 集成门** `pytest Agent/tests/integration -q -o log_cli=false`：**84 通过，5 连跑全绿**（B07-C3.1 基线 76 + 本段 8 = thread list 真实库非 UTC offset 对拍 2 + 持久化 e2e 5（`test_canonical_persistent_e2e.py` 新文件：全流程 thread→run→wait→resume→transcript→SSE / 重启后重建组合根读回 / busy 守卫 / 取消收敛释放租约 / ready 探针）+ `create_if_thread_free` 选择语义反例 1）。
- **G 项最终验证门暴露并修复 1 项二次缺陷**：`test_orphan_lease_recovery_explicit_only` 间歇失败——D 项初版修复仅加 `run_id` tiebreaker（确定性），未含 **nonterminal 优先**语义，反例曾锁定 `min(run_id)` 与 orphan 测试"报告 RUNNING 行"期望矛盾。二次修正：`_create_if_thread_free_once` 加 nonterminal 优先因子（`CASE WHEN status IN (nonterminal) THEN 0 ELSE 1 END, created_at, run_id`）；协议 docstring 正式化选择语义；契约替身同步同一语义 + 对齐测试；`fail_orphaned_executing` 扫描补 tiebreaker（多实例锁顺序一致）；反例改写为双语义锁定。修复后集成门 5 连跑 84/84 全绿。
- **Chroma 持久库零触碰**：22 文件、总大小 15,632,462 B 与历史基线一致；测试全程替身/空实现，未触碰 Chroma。
- 实施细节见[B07-C3 批次文件](../docs/v1.0/06-实施执行/batches/B07-C3-canonicalAPI完整度与健康检查.md)实施记录追加段（B07-C3.2）。

当前验证记录（2026-09-03，B07-C3.1 Thread 历史列表语义修正批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**1091 通过、1 跳过（既有 `RUN_INTEGRATION_TESTS` 门），0 失败**（216.41s；B07-C3 基线 1014 + 本批新增 contract 新文件 58 + `test_persistent_harness.py` 3 + api 16 = 1091，账目吻合）。
- **MySQL 集成门** `pytest Agent/tests/integration -q -o log_cli=false`：**76 通过**（3.79s；B07-C3 基线 67 + 本批新增 9 = 76）。
- **新增 contract（58 + 3）**：`contract/test_thread_cursor.py` 20 项（cursor 编解码往返/不透明性/空白·畸形 base64·非法 JSON·字段集合·类型·非法时间·无时区·非 canonical ID·超长参数化拒绝）；`contract/test_thread_pagination.py` 38 项（InMemory `list_page` owner 隔离/DELETED 排除/`(updated_at, thread_id)` 倒序 tie-break/多页拼接零重复零遗漏/cursor 往返/limit 与 cursor 非法拒绝/touch 三态与"只改 updated_at"；MySqlThreadStore SQL 形状契约——过滤/排序/cursor 条件下推参数化 SQL、`LIMIT limit+1`、cursor 不拼进 SQL、非法参数不下发 SQL）；`test_persistent_harness.py` 40 项（+3：touch 接线——活动后 updated_at 变化/touch 失败不破坏 Run 终态/越权不 touch）。
- **新增 api（16）**：`api/test_canonical_api.py` 69 项（53 → 69）——TestThreadList 4 → 16（原 4 项保留 + DELETED 排除且单条 GET 语义不回归/稳定排序 tie-break/updated_at 字段/多页翻页零重复零遗漏/next_cursor 基于本页末行/limit 边界 422/cursor 畸形 422/跨用户 cursor 不泄露）。
- **新增集成（9）**：`integration/test_mysql_thread_list.py` 8 项（真实授权库：授权库名断言/迁移账本 [1,2,3,4] 只读核验/分页翻页零重复零遗漏/owner 隔离/DELETED 过滤/next_cursor 解码/touch 真实生效与三态/InMemory 同数据集逐页对拍含 next_cursor 逐字节一致）；`test_mysql_persistent_harness.py` 27 项（+1：真实库 Run 完成后 threads.updated_at 推进且列表首页为最近活动 Thread）。
- **Chroma 持久库零触碰**：门前与门后两次采样一致——22 文件、总大小 15,632,462 B（与历史基线一致）、SHA256 组合指纹 `6da13bb3e22f10ab2bfe01faebe6391d010e29274099e8a35caded1f6e817a43`（会话内固定拼接算法自比；哈希串与历史记录不可直比，以文件数与总大小为准）。
- **删除风险扫描**：新增 `threads/thread_cursor.py`、`threads/repository.py`、`threads/memory_repository.py` 零 DELETE/TRUNCATE/DROP/ALTER/INSERT；`infrastructure/persistence/thread_store.py` 零 DELETE/TRUNCATE/DROP/ALTER（本批唯一新增写语句为 `touch` 的受限 `UPDATE ... SET updated_at ... WHERE thread_id = %s AND status <> %s`，预期内）；canonical 端点集合未变（20 = 12 GET + 8 POST，POST 仅写新授权库 `heritage_agent_v1`），无任意改 Thread 的公开接口。
- 实施细节见[B07-C3 批次文件](../docs/v1.0/06-实施执行/batches/B07-C3-canonicalAPI完整度与健康检查.md)实施记录追加段（B07-C3.1）。

当前验证记录（2026-09-03，B07-C3.3 canonical API 错误回显安全边界修复批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**1137 通过、1 跳过（既有门），0 失败**（206.32s；B07-C3.2 基线 1125 + 本批新增反例 12 = 1137，账目吻合）。
- **新增 api（12）**：`api/test_error_redaction.py` 新文件——`TestValidationInputNotEchoed` 5 项（非法 path thread_id / path run_id / cursor / query limit / body 自定义 validator 的 sentinel 均不回显进 422 响应）+ `TestFixedMessages` 4 项（404/409 message 固定文案精确断言：Thread 不存在 / 对话正被另一个运行占用（占用 Run 经 details.active_run_id 传递）/ 该 Thread 无 Plan / Base Revision 不一致（冲突标识移入 details））+ `TestNoRegression` 3 项（合法请求 / 错误 payload 键集合 / 401 认证先于任何校验）。
- **实现修复（11 处，canonical HTTP 错误出口安全边界）**：`api_v1/errors.py` ValueError handler 固定文案（缺陷本体：原 `f"请求校验失败: {exc}"` 经异常文本回显原始输入）+ `_safe_error_items` 对自定义 validator 的 `value_error` msg（异常原文，可内嵌输入）脱敏为固定文案；`api_v1/routes.py` 4 处（Thread 不存在 / Revision 不存在于该 Plan / 该 Thread 无 Plan / Base Revision 不一致）；`runtime/guard.py`、`runtime/harness.py`、`runtime/persistent_harness.py` 各 2 处（THREAD_BUSY / THREAD_NOT_FOUND / RUN_NOT_FOUND）。不新建私有错误码，HarnessError payload 形状与 `http_status_for` 体系不变，统一 422 行为保留。
- **红-绿实测**：临时还原缺陷 handler 后反例 3 failed（path/run_id/cursor 全红）；body validator 反例修复前 1 failed（泄露实锤）；修复后 12 passed。
- **contract 门** 523 passed、**MySQL 集成门** 84 passed（实现修复后均复跑，零回归）。
- **Chroma 持久库零触碰**：门前/门后采样一致——22 文件、总大小 15,632,462 B（与历史基线一致）、会话内文件内容+路径组合 SHA256 同值。
- 实施细节见[B07-C3 批次文件](../docs/v1.0/06-实施执行/batches/B07-C3-canonicalAPI完整度与健康检查.md)实施记录追加段（B07-C3.3）。

当前验证记录（2026-09-03，B07-C3.4 persistent Harness busy message 回显修复批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**1137 通过、1 跳过（既有门），0 失败**（201.65s；与 B07-C3.3 终态一致——本批零新增默认门测试）。
- **MySQL 集成门**：**84 通过**（本批无新增测试——既有 `integration/test_canonical_persistent_e2e.py` `test_busy_guard_via_api_second_run_conflict` 由"仅断言 code"加强为完整安全边界反例：经 `build_canonical_persistent_composition` + 真实授权库 + `create_app`/TestClient 走到 `PersistentHeritageHarness` busy 分支，断言 409/THREAD_BUSY、message 严格等于固定文案且不含 Thread ID 与 active Run ID、details 受控传递、第二个请求不改变首个 Run 的执行租约（`runs.execution_token` 前后一致非空）与业务状态）。
- **红-绿实测**：修复态 1 passed → 还原缺陷 f-string 后 1 failed（断言输出即泄露原文）→ 恢复后全绿；既有测试无任何对旧 busy message 文本的断言。
- **PersistentHeritageHarness 错误出口复核**：20 个 HarnessRuntimeError 构造点逐一分类——固定文案 17、本批修复 1（busy）、持久化诊断字段 2（`runs.error_message`，非 HTTP 出口：RunResponse 无该字段、ERROR 事件只由 loop.py 发射固定文案）、受控枚举值 1（`_transition` 状态机词表）。
- **Chroma 持久库零触碰**：门前/门后采样一致——22 文件、总大小 15,632,462 B（与历史基线一致）、会话内文件内容+路径组合 SHA256 同值。
- 实施细节见[B07-C3 批次文件](../docs/v1.0/06-实施执行/batches/B07-C3-canonicalAPI完整度与健康检查.md)实施记录追加段（B07-C3.4）。

当前验证记录（2026-09-04，B07-C3.5 文档事实边界修正批次，纯文档修正）：

- **未运行任何测试**：本批仅修正文档表述（canonical 端点写入语义的事实边界），零代码/测试/配置变更，运行时行为零变化，无需重跑回归门；此前默认门 1137 通过 1 跳过、集成门 84 通过的 B07-C3.4 终态账目不变。
- **端点统计证据**：`Agent/api_v1/routes.py` 装饰器枚举——主 router 17 个装饰器（9 GET + 8 POST）+ health_router 3 个 GET = **12 GET + 8 POST = 20**；8 个 POST 仅写新授权库 `heritage_agent_v1`。
- **错误表述清除复扫**：`Agent/docs/v1.0/**/*.md` 与 `Agent/tests/README.md` 中"20 端点全部只读/全只读/端点仍全部只读"等错误及等价误导表述命中 **0**（修正 6 文件共 18 处文档变更 = 15 处错误表述修正 + 3 处预防性澄清，逐项算式见批次文件；限定准确的"6 个新增端点均为 GET 只读/健康探针"类表述保留）。
- **文档相对链接审计**：本批触碰文档相对链接 0 坏链。
- 实施细节见[B07-C3 批次文件](../docs/v1.0/06-实施执行/batches/B07-C3-canonicalAPI完整度与健康检查.md)实施记录 B07-C3.5 小节。

当前验证记录（2026-09-04，B07-C3.6 canonical 本地运行与故障恢复加固批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**1171 通过、1 跳过（既有门），0 失败**（193.47s；B07-C3.5 终态 1137 + 本批新增 34）。
- **api 门**：**243 通过**（215 + 本批新增 28，全部在 `api/test_dev_server.py`：端口解析范围校验 9、verify URL 严格校验与 step 可调用校验 5、`create_app` 失败双释放 1、幂等退出清理 6、`main` 生命周期（先解析端口再装配/uvicorn 抛错仍清理/清理失败不掩盖原始异常）7）。
- **contract 门**：**529 通过**（523 + 本批新增 6：`contract/test_persistence_composition.py` 连接池关闭幂等/关闭后 acquire fail-closed/建连失败文本无凭据（monkeypatch pymysql 零网络）/迁移失败关池再抛 4 + readiness probe 迁移账本完整性 2）。
- **MySQL 集成门**：**85 通过**（84 + 本批新增 1：`integration/test_canonical_persistent_e2e.py` `test_api_after_composition_close_returns_fixed_500`——组合根关闭后 API 请求经 500 兜底返回固定文案，内部异常文本不回显）。
- **账本完整性语义收紧的兼容核对**（非红-绿流程：实现先修、测试随后新增，定向门一次通过）：既有 `test_healthy_when_connected_and_ledger_applied` 账本替身 (1,2,3,4) 恰为代码迁移全集，probe 新增"账本缺版本 → not_ready"分支后既有断言不变；新增"不完整 → not_ready（固定句式）"与"账本含全集之外版本仍 healthy（前向兼容）"两个方向反例。`main()` 端口校验移到装配之前属 fail-fast 修正，`test_rejects_invalid_port_without_building` 断言非法端口时装配函数零调用。
- **Chroma 持久库零触碰**：门后采样一致——22 文件、总大小 15,632,462 B（与历史基线一致）。
- 实施细节见[B07-C3 批次文件](../docs/v1.0/06-实施执行/batches/B07-C3-canonicalAPI完整度与健康检查.md)实施记录 B07-C3.6 小节。

当前验证记录（2026-09-04，B07-C3.7 dev_server 异步资源生命周期修复批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**1178 通过、1 跳过（既有门），0 失败**（201.49s；C3.6 终态 1171 + 本批净增 7）。
- **api 门**：**250 通过**（243 + 净 7：`api/test_dev_server.py` 37 → 44——同步入口在运行事件循环内零资源 fail-closed 1、验收反例 A/B/C（异步装配失败 client 函数内真正关闭 [fake 与真实 httpx `is_closed` 双变体]/create_app 失败双关闭且原始异常不覆盖/正常装配幂等异步关闭无 pending task）5、异步清理失败 stderr 收集不掩盖 1、C3.6 错误契约 `test_skips_sync_close_inside_running_loop` 删除并改写为显式失败断言 2）。
- **contract 门**：**529 通过**（无新增，C3.6 终态不变）；**MySQL 集成门**：**85 通过**（dev_server 不在集成门加载路径，零回归）。
- **Chroma 持久库零触碰**：门后采样一致——22 文件、总大小 15,632,462 B（与历史基线一致）。
- 实施细节见[B07-C3 批次文件](../docs/v1.0/06-实施执行/batches/B07-C3-canonicalAPI完整度与健康检查.md)实施记录 B07-C3.7 小节。

当前验证记录（2026-09-04，B07-C3.7.1 dev_server 同步清理入口事件循环内零清理 fail-closed 修正批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**1180 通过、1 跳过（既有门），0 失败**（216.72s；C3.7 终态 1178 + 本批净增 2）。
- **定向门**（两轮反例核验均一致）：**66 通过**（`api/test_dev_server.py` 46 + `contract/test_persistence_composition.py` 20；C3.7 终态 44 + 本批净 2——删除错误契约 `test_sync_close_inside_loop_reports_without_masking`〔C3.7 曾把"组合根已关闭 + client 未关闭 + 警告返回"断言为通过〕改写为 `test_sync_close_inside_loop_fails_closed_before_any_cleanup`〔loop 内同步 close 抛错且零部分清理 + 随后异步入口真正关闭〕+ 异步部分失败隔离反例 d/e 2 项）。
- **api 门**：**252 通过**（250 + 净 2）；**contract 门**：**529 通过**（无新增）；**MySQL 集成门**：**85 通过**（dev_server 不在集成门加载路径，零回归）。
- **Chroma 持久库零触碰**：门后采样一致——22 文件、总大小 15,632,462 B（与历史基线一致）。
- 实施细节见[B07-C3 批次文件](../docs/v1.0/06-实施执行/batches/B07-C3-canonicalAPI完整度与健康检查.md)实施记录 B07-C3.7.1 小节。

当前验证记录（2026-09-04，B07-C4 canonical Harness 上下文与能力接线批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**1212 通过、1 跳过（既有门），0 失败**（201s；C3.7.1 终态 1180 + 本批净增 32）。
- **api 门**：**254 通过**（252 + 净 2：新增 `api/test_context_capability_api.py`——内存组合根 HTTP e2e，断言模型收到 ContextAssembler 组装的 context 与目录过滤后的 allowed_tools）。
- **contract 门**：**559 通过**（529 + 净 30：新增 `contract/test_context_capability_binding.py`——9 项固化事实的组件/Run 级反例覆盖，含全部调用被过滤时 executor 零调度 + 审计事件照发、组装故障统一 FAILED 无部分写入、构造期依赖缺失 fail-closed）。
- **MySQL 集成门**：**87 通过**（85 + 净 2：新增 `integration/test_mysql_context_binding.py`——真实持久化路径模型收到 context/allowed_tools、组装故障安全 FAILED 模型零调用）。
- **Chroma 持久库零触碰**：门后采样一致——22 文件、总大小 15,632,462 B（与历史基线一致）。
- 实施细节见[B07-C4 批次文件](../docs/v1.0/06-实施执行/batches/B07-C4-canonicalHarness上下文与能力接线.md)。

当前验证记录（2026-09-05，B07-C4 修正批次：同 Thread 授权历史正文解析，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**1236 通过、1 跳过（既有门），0 失败**（234s；C4 终态 1212 + 本批净增 24：`contract/test_transcript_resolver.py` 新建 16 项 + assembler 一致性守卫 5 项 + Run 级窗口/resume 反例 3 项）。
- **api 门**：**254 通过**（持平；`api/test_context_capability_api.py` 断言翻转为"同 Thread 授权历史正文进入模型输入"）。
- **contract 门**：**583 通过**（559 + 净 24，与默认门净增一致）。
- **MySQL 集成门**：**87 通过**（持平；`integration/test_mysql_context_binding.py` 断言翻转为真实 MySQL 持久化路径授权正文进入模型输入；`test_migration_ledger_untouched` 账本 `[1,2,3,4]` 硬断言当日复跑通过）。
- **定向门**（3 个契约测试文件 `test_context_assembly` / `test_context_capability_binding` / `test_transcript_resolver`）：**64 通过**。
- **Chroma 持久库零触碰**：门后采样一致——22 文件、总大小 15,632,462 B（与历史基线一致）。
- 修正记录见[B07-C4 批次文件](../docs/v1.0/06-实施执行/batches/B07-C4-canonicalHarness上下文与能力接线.md) §16（C4 初次实施历史数字见上条，未改写）。

当前验证记录（2026-09-06，B07-C4.1 Transcript 精确窗口读取边界修正批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**1241 通过、1 跳过（既有门），0 失败**（C4 修正批次终态 1236 + 本批净增 5：`contract/test_transcript_resolver.py` 精确读取反例 4 项 + `contract/test_threads.py` `get_messages_by_ids` 内存语义 1 项）。
- **api 门**：**254 通过**（持平）。
- **contract 门**：**588 通过**（583 + 净 5，与默认门净增一致）。
- **MySQL 集成门**：**90 通过**（87 + 净 3：`integration/test_mysql_persistence.py` `get_messages_by_ids` 精确/跨 Thread 语义 2 项 + `integration/test_mysql_context_binding.py` 真实库全链路窗口外历史排除 1 项；`test_migration_ledger_untouched` 账本 `[1,2,3,4]` 硬断言复跑通过）。
- **定向门**（契约 6 文件含 resolver/threads/assembler/binding 等）：**140 通过**；MySQL 集成 2 文件（persistence/context_binding）：**45 通过**。
- 本批核心验证点：resolver 源码级（`inspect.getsource` 无全量列表读取路径）+ 行为级（owner spy 只收到显式引用 ID）双检查；长历史 Thread（50 条窗口外）窗口外正文绝不进入模型输入；仓储乱序返回时输出仍按引用序；SQL 参数化注入形态 ID 按普通值处理、空 ID 集合不触库。
- **Chroma 持久库零触碰**：门后采样一致——22 文件、总大小 15,632,462 B（与历史基线一致）。
- 实施记录见[B07-C4 批次文件](../docs/v1.0/06-实施执行/batches/B07-C4-canonicalHarness上下文与能力接线.md) §16.9（C4 修正批次历史数字见上条，未改写）。

当前验证记录（2026-09-06，B07-C4.2 内存精确读取修正批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **默认快速回归门** `unit + component + api + contract`：**1244 通过、1 跳过（既有门），0 失败**（C4.1 终态 1241 + 本批净增 3：`contract/test_threads.py` `TestTranscriptExactReadNoScan`——毒药对象 + 索引槽探针不扫描反例、同存储重复 message_id 保留、白盒乱序注入排序责任）。
- **api 门**：**254 通过**（持平）。
- **contract 门**：**591 通过**（588 + 净 3，与默认门净增一致）。
- **MySQL 集成门**：**90 通过**（持平；MySQL 精确读取与 persistent Harness e2e 不回归，账本 `[1,2,3,4]` 硬断言复跑通过）。
- **定向门**（contract `test_threads.py` + `test_transcript_resolver.py`）：**48 通过**。
- 本批核心验证点：运行时毒药对象（属性读取/相等/哈希计数）+ 索引槽探针（取值键记录/迭代计数）行为级证明——窗口外对象零触碰、仅显式请求 ID 槽被访问、空集合与未知 Thread 零触碰；毒药机制经 C4.1 扫描版实现（一次性脚本复现，未改动文件）对照验证非恒真（扫描版计数 2、本批 0）；同 Thread 重复 message_id 全部冲突记录保留返回、resolver fail-closed 端到端反例继续通过；不使用源码字符串 grep 替代行为测试。
- **Chroma 持久库零触碰**：门后采样一致——22 文件、总大小 15,632,462 B（与历史基线一致）。
- 实施记录见[B07-C4 批次文件](../docs/v1.0/06-实施执行/batches/B07-C4-canonicalHarness上下文与能力接线.md) §16.10（C4.1 历史数字见上条，未改写）。

当前验证记录（2026-09-06，B07-C5 canonical 非遗知识检索能力批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **全门实测**：`pytest Agent/tests -q` **1578 通过、1 跳过（既有门）、2 失败**（224s）；失败 2 项为 `evaluation/test_memory_evaluation.py::TestL3Stability`（本机无 Redis 服务 127.0.0.1:6379 连接拒绝——旧系统记忆评估测试的环境性既有依赖，evaluation 不属默认门口径，与本批零交集：本批未触碰旧 memory 层）。
- **分层门**：unit+component+user_interaction **399 通过、1 跳过**（持平）；contract 门 **659 通过**（基线 591 + 本批 68：`test_knowledge_corpus.py` 38 + `test_knowledge_binding.py` 30，含核验轮反例 4）；api 门 **259 通过**（基线 254 + 本批 5：`test_knowledge_api.py` HTTP e2e）；MySQL 集成门 **94 通过**（基线 90 + 本批 4：`test_mysql_knowledge_binding.py` 真实授权库 persistent Harness e2e）。分层账目核对：399+659+259+94 = 1411 = 默认门排除 evaluation 后的通过数。
- **本批固化事实**：新版独立语料检索三态失败语义（未装配留空继续/失败统一 KNOWLEDGE_DEGRADED 固定文案不泄漏/零命中空注入）；evidence 经 B04 KNOWLEDGE section 正规注入（budget=8 反例固化 KNOWLEDGE 整体进 dropped_sources）；检索 query 仅 user_input.strip()；Profile 白名单制（问答 Profile 空工具集 + 知识检索必需 → 检索器缺席 Run FAILED；通用 Profile 不收紧）；旧 Chroma 路径隔离（等于或位于 `Agent/data/chromadb` 内构造期 ValueError）。
- **两轮反例核验修复 2 项**：检索器 `top_k<1` 由静默钳制改为显式 ValueError（与索引实现一致）；非 KNOWLEDGE_DEGRADED 的 HarnessRuntimeError 由透传改为归一化固定文案（新增幂等透传同对象反例）。
- **Chroma 持久库零触碰**：门后采样一致——22 文件、总大小 15,632,462 B（与历史基线一致）；`heritage_agent_v1` 迁移账本 [1,2,3,4] 硬断言 + 库中无 knowledge 相关表（零 DDL）真实库复跑通过。
- 实施细节见[B07-C5 批次文件](../docs/v1.0/06-实施执行/batches/B07-C5-canonical非遗知识检索能力.md)。

当前验证记录（2026-09-06，B07-C5.1「测试检索替身禁止进入生产装配」修正批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **缺陷修正**：C5 初版生产 env 工厂实际接受 hashing 测试替身装配 Chroma（缺陷测试 `test_factory_assembles_chroma_retriever` 曾把它当作通过）。C5.1 建立显式程序化生产能力标记（`Agent/knowledge/capability.py`：`production_semantic_embedding` / `production_knowledge_retrieval`，严格 `is True` 判定），生产 env 工厂与 canonical 组合根对替身/未标记实现 fail-closed，且拒绝零持久化副作用（不创建 Chroma client/collection/目录、不建立 MySQL 连接）。
- **分层门**：contract 门 **668 通过**（C5 终态 659 + `test_knowledge_corpus.py` 净增 9：TestKnowledgeConfig 新增 2 + TestProductionCapabilityMarkers 新类 7，另 1 项缺陷测试原位改写为拒绝反例；`test_knowledge_binding.py` 30 持平）；MySQL 集成门 **97 通过**（C5 终态 94 + 本批 3：`test_mysql_knowledge_binding.py` 组合根拒绝反例）；unit+component **399 通过、1 跳过**、api **259 通过**（均持平，显式测试装配路径不受标记约束）。分层账目核对：399+668+259+97 = 1423；全门 **1590 通过、1 跳过、2 失败**（239s；2 失败仍为 `evaluation/test_memory_evaluation.py::TestL3Stability` Redis 127.0.0.1:6379 连接拒绝——与 C5 终态完全一致的环境性既有失败，evaluation 不属默认门口径，与本批零交集）。
- **本批固化事实**：`HashingEmbeddingProvider.production_semantic_embedding = False`、`InMemoryKnowledgeRetrieval.production_knowledge_retrieval = False`（替身自证非生产）；`CorpusKnowledgeRetriever` 结构声明 True + 嵌入标记透传注入 provider（替身构造的检索器同样被拒）；组合根双重校验先于 `load_persistence_config`；判定依据为程序化属性，不是类名字符串/环境名称/文档注释。
- 实施细节见[B07-C5 批次文件](../docs/v1.0/06-实施执行/batches/B07-C5-canonical非遗知识检索能力.md) §13（全门与 Chroma 指纹复核数字以该节补记为准）。

当前验证记录（2026-09-06，B07-C5.2「本地 bge-small-zh 正式 embedding provider 接线」批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批新增**：`Agent/knowledge/bge_embedding.py` `LocalBgeEmbeddingProvider`（用户选型本地 `bge-small-zh`，MIT 许可；离线 CPU 加载 `local_files_only=True`，不下载/不联网/无远程代码执行面；构造链路径/文件/依赖/加载/维度/冒烟编码全 fail-closed——失败则无实例；逐条编码与单条同路径保证逐位确定性；实例级 Lock 串行化；`close()` 显式释放）。配置三键扩五键（`AGENT_KB_EMBEDDING_BACKEND` 必须恰为 `local_bge` + `AGENT_KB_EMBEDDING_MODEL_PATH`），provider 来源二选一（注入或 env 构造，双源拒绝），工厂在 Chroma 构造前失败零持久化副作用。
- **分层门**：contract 门 **696 通过**（C5.1 终态 668 + 新文件 `test_bge_embedding.py` 28：provider 单元 10 + 构造期 fail-closed 6 + 工厂接线 7 + 真实 BGE synthetic 语义检索 3 + 内存 Harness e2e 2）；api 门 **260 通过**（259 + 1：真实 BGE HTTP e2e）；MySQL 集成门 **98 通过**（97 + 1：真实 BGE + 临时 Chroma + 真实库 persistent Harness e2e）；unit+component **399 通过、1 跳过**（32+367，持平）。分层账目核对：32+367+696+260+98 = 1453；全门 **1620 通过、1 跳过、2 失败**（246.66s；2 失败仍为 `evaluation/test_memory_evaluation.py::TestL3Stability` Redis 127.0.0.1:6379 连接拒绝——与 C5/C5.1 终态完全一致的环境性既有失败）。
- **真实 BGE synthetic 语义检索证据**：互不混淆夹具语料（皮影戏/秦腔/剪纸/玄武岩【无关对照】）+ 测试临时目录新版 Chroma——中文 query top1 各归其位、无关条目不构成 top1；BGE 排序与 hashing 字面替身排序不同（检索结果不源于固定关键词匹配）；真实 BGE evidence 与 provenance 经内存/HTTP/MySQL persistent 三路径进入模型 Context；检索失败仍三态②固定文案 + 无 assistant 写入。
- **本批固化事实**：`LocalBgeEmbeddingProvider` 是当前唯一声明 `production_semantic_embedding = True` 的实现（仅当真实本地模型加载 + 冒烟编码验证成功后实例才存在）；查询不加 BGE 指令（与"query 仅由 user_input 构成"严格一致，指令开关属后续优化）；模型缺失环境 `test_bge_embedding.py` 整体 skip（不下载模型）。
- **Chroma 持久库（含 evaluation 既有写入事实）**：contract/api/component/integration/unit 各目录单跑前后 `chroma.sqlite3` mtime 与内容 SHA-256 完全不变（C5.2 新增代码与测试对旧 Chroma 零直接访问）；**既有事实**：`evaluation/test_memory_evaluation.py`（旧系统评估测试）每次运行真实写旧 `chroma.sqlite3`（内容 hash 逐次变化、size 恒 12,697,600 B 原地写入【C5.3 复核修正：初版误记 12,696,800 B】）——非 C5.2 引入，后续指纹比对须排除 evaluation 前提。【C5.3 措辞修正】初版此处"C5.2 终态基线"的说法不准确：C5.2 采样时旧库已是**被 C5.2 期间全量 evaluation 运行写入后的状态，不是旧库原貌**——"C5.2 新代码零直接访问"与"曾运行的全量 evaluation 实际写入旧库"是两个事实，不得以后者掩盖前者或反之；采样状态数据（22 文件 / 15,632,462 B）仍留档于批次文件 §14.8。
- 实施细节见[B07-C5 批次文件](../docs/v1.0/06-实施执行/batches/B07-C5-canonical非遗知识检索能力.md) §14。

当前验证记录（2026-09-06，B07-C5.3「本地 BGE 异步安全与旧 Chroma 测试隔离修正」批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批修复一（异步阻塞）**：`LocalBgeEmbeddingProvider.embed_documents`/`embed_query` 实际经 `await asyncio.to_thread(...)` 在工作线程执行 CPU 编码（C5.2 实现在持锁协程内同步调用，阻塞事件循环）；实例级 `asyncio.Lock` 仍负责串行化（锁内不执行 CPU 推理）；`_encode_sync` 异常包装为不含内部路径/模型细节/traceback 文本的固定文案 `ValueError`；close 生命周期语义明确并写入 docstring（close 立即生效于后续请求、进行中编码持局部引用自然完成、close 不获取编码锁、幂等、无未回收 task）。
- **本批修复二（测试隔离）**：新建 `Agent/tests/contract/test_legacy_chroma_readonly_guard.py` 只读防护 2 项（22 文件结构集合固化 + 无 WAL/SHM/journal 残留 + 主库 12,697,600 B / 总大小 15,632,462 B 固化；**刻意不固化内容 hash 与 mtime**——evaluation 运行会改写，固化会把历史污染误算到当次门）；写入链只读定位：`evaluation/test_memory_evaluation.py:503/532` → `MemoryCoordinator()` → `get_vector_store()` → `PersistentClient` 打开旧库即向 `acquire_write` 表追加一行（打开行为追加写入，非向量数据修改）。
- **evaluation 隔离口径（后续默认回归命令）**：canonical 默认回归门 = 显式四目录 `pytest Agent/tests/unit Agent/tests/component Agent/tests/api Agent/tests/contract`（不收集 evaluation、不触发旧库写入）；MySQL 集成门单独 `pytest Agent/tests/integration`。**`pytest Agent/tests`（全门）与 `pytest Agent/tests/evaluation` 会写旧 `Agent/data/chromadb`**——如需运行必须明确声明"本次运行会写旧库"并另行指纹记录，不得计入零触碰口径；本批未修改旧 evaluation 测试、旧 Chroma、旧业务代码。
- **本批实测（逐命令前后指纹链式对比，全部一致 `8fbb8143…`）**：contract `test_bge_embedding.py` 33 通过（28+5 新 async/close 竞态：事件循环可调度/并发正确且串行/进行中编码完成+close 拒绝/close 竞争安全/异常消息脱敏）；api `test_knowledge_api.py` 6 通过；integration `test_mysql_knowledge_binding.py` 8 通过（迁移账本 [1,2,3,4] 不回归）；防护 2 通过；collect-only 1630 无收集错误；**canonical 默认门 1362 通过 1 跳过**（C5.2 四目录 1356 + 新增 7）；integration 门 98 通过。evaluation 2 个 Redis 环境失败不计入默认门（既有边界维持）。
- 实施细节见[B07-C5 批次文件](../docs/v1.0/06-实施执行/batches/B07-C5-canonical非遗知识检索能力.md) §15。

当前验证记录（2026-09-06，B07-C5.4「新版知识库语料导入与版本管理基础能力」批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批新增测试**：contract `test_corpus_ingestion.py` 43 项（导入清单严格 schema 反例矩阵 18 / 确定性切块 5 / revision 生命周期 7 / 索引失败语义 3 / 发布指针 2 / published 检索 provenance 5 / 精确清理 3——全部经合成语料与内存替身，零 MySQL/Chroma 依赖）；integration `test_mysql_corpus_ingestion.py` 12 项（v5 账本与 `uq_kb_revision_collection` 唯一约束 3 / `MySqlKnowledgeCorpusStore` 真库行为 5 / 真 MySQL + 真临时目录 Chroma 全链路 provenance 2 / 空库从头升级 v1..v5 1 / heritage_db 表数只读不变 1）。integration 层文件 `pytestmark = [pytest.mark.asyncio, requires_mysql]`（asyncio mark 必须显式，不会从既有文件继承）。
- **既有测试期望与迁移链前向扩展同步（首轮门禁 9+4 失败的修复）**：C5.2/C5.3 时代测试把"迁移账本全集 = [1,2,3,4]"硬编码为字面量，v5 加入后过时（产品代码零缺陷）。修复原则：账本断言一律改为动态引用代码内 `MIGRATIONS` 全集——`test_persistence_schema.py` 6 处（含空库建表数 8→11、2 测试改名）、`test_persistence_composition.py` 2 处（probe 替身账本动态化）、`test_canonical_composition.py` 1 处（fake cursor fetchall 动态化）、`test_mysql_knowledge_binding.py`/`test_mysql_thread_list.py` 各 1 处 + docstring 措辞更新、`test_mysql_persistent_harness.py` 2 处（1 测试改名 `test_apply_pending_idempotent_covers_full_chain`）。未来加 v6 不再破账本断言。
- **本批实测（逐命令前后指纹链式对比，全部一致 `8fbb8143…`）**：contract `test_corpus_ingestion.py` 43 通过；contract `test_bge_embedding.py` 33 通过（BGE 不回归）；collect-only 1685 无收集错误；**canonical 默认门 1405 通过 1 跳过**（C5.3 四目录 1363 + 新增 43）；integration 门 110 通过（98 + 新增 12）。evaluation 169 项本批未运行（既有边界维持）。
- **DB 只读核验（命令序列后）**：`heritage_db` 34 表前后不变；`heritage_agent_v1` 12 表（9 既有 + v5 `kb_corpora`/`kb_revisions`/`kb_publications`）；迁移账本 `[1,2,3,4,5]`。一次性只读核验脚本验证后已删除。
- 实施细节见[B07-C5 批次文件](../docs/v1.0/06-实施执行/batches/B07-C5-canonical非遗知识检索能力.md) §16。

当前验证记录（2026-09-06，B07-C5.4 状态收敛修正，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **修复范围**：初版语料服务在索引写入成功、最终 `indexing → ready` CAS 失败时可能遗留 `indexing` 状态。修复后将最终状态提交纳入同一收敛阶段：若仍可落库则 CAS 标记 `failed` 并写固定安全摘要；若 `failed` 也无法确认提交，则明确抛“最终状态未知，需人工恢复”，不伪称已失败。
- **新增反例**：contract `test_corpus_ingestion.py` 新增 2 项（内存索引已写后 ready 提交失败 → failed；ready/failed 均不可提交 → 明确状态未知）；integration `test_mysql_corpus_ingestion.py` 新增 2 项（真 MySQL store 中 ready 提交失败 → failed、无 publication；真实临时库先应用 v1–v4、再只应用 v5）。
- **实测**：contract `test_corpus_ingestion.py` **45 通过**；MySQL integration `test_mysql_corpus_ingestion.py` **14 通过**；canonical 默认门 **1407 通过、1 跳过**；完整 integration 门 **112 通过**；四目录 collect-only **1408 项、无收集错误**。全部实际命令前后旧 `Agent/data/chromadb` 全文件内容汇总 SHA-256 均为 `85173a53614fe6ad6ca9aac90ae42628a1e9df2ee2fc381f3239fc8f90241b85`；未运行 evaluation。
- 实施细节见[B07-C5 批次文件](../docs/v1.0/06-实施执行/batches/B07-C5-canonical非遗知识检索能力.md) §16.9。

当前验证记录（2026-09-07，B07-C6「heritage_db 只读盘点、语料映射与导入预览」批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2）：

- **本批新增测试**：contract `test_heritage_corpus_source.py` 36 项——allow-list 边界 9（显式列清单 SELECT 无 `*`、information_schema 参数化、仅登记源表、默认库/只读标志/缺列/保留发布状态列 fail-closed、DB 异常脱敏、工厂失败包装、列核对）+ 列核对 3 + 映射边界 11（空正文/缺名/超长不截断/代理对整行拒绝/控制字符与换行/重复 identity/主键缺失/缺类别进聚合/图片仅计数/图集空计数）+ 不可变与 JSON 安全 3 + 预览确定性与许可门 7（同快照重放逐位一致、占位许可不产字节、确认许可字节经 C5.4 预检对齐、许可门拒绝、拒绝报告不含正文、聚合覆盖全部可读行）+ 合成 e2e 2（manifest → C5.4 管线 → published 检索 provenance 回指 heritage_id；scope fail-closed）+ 版本失效语义 1（更新/删除 → 新 revision 不覆盖、指针切换后删除条目退出检索、同 hash 幂等）。全部内存替身，零 MySQL/Chroma/网络依赖。
- **本批新增 integration（只读）**：`test_mysql_heritage_source.py`——经 `open_read_only_heritage_connection`（session 只读事务模式强制）做真实库只读检查：连接默认库与只读标志断言、`heritage_api_heritage` 真实列集合通过登记核对、抽取行数与 `COUNT(*)` 独立复核、候选/拒绝计数闭合、identity 唯一、占位许可 `manifest_bytes is None`、抽取前后业务库证据指纹（表数/源表列数/行数/UPDATE_TIME 可用表数）不变；输出仅脱敏聚合。门控沿用 `AGENT_DB_*`（未配置整体 skip）。
- **本批实测**：contract `test_heritage_corpus_source.py` **36 通过**；integration `test_mysql_heritage_source.py` **3 通过**（真实库只读）；**canonical 默认门 1443 通过 1 跳过**（C5.4 修正后 1407+1 + 本批 36）；**integration 门 115 通过**（112+3）；五目录 collect-only 1559 无收集错误；逐命令前后旧 Chroma 指纹链式全部一致（22 文件 / 15,632,462 B / `8fbb8143…`）。evaluation 未运行（既有边界维持）。
- **真实库盘点（integration 输出，脱敏聚合）**：`heritage_api_heritage` 19 列/32 行 → 32 候选 0 拒绝；国家级 18/省级 12/市级 2；预计 chunk 142；空值与富文本清洗统计均为空（现有数据完整且无 HTML 标记）；主图 32/图集 178（仅计数）；抽取前后业务库证据指纹一致。
- **边界口径**：本批不创建/不发布正式 corpus revision，不写正式索引，不修改 `heritage_db`（零 DDL/DML/写探测）；连接账号为本机既有高权限账号（root），缓解 = session 级 READ ONLY + 仅参数化 SELECT + 前后指纹证据；专用只读账号属用户决策。实施细节见[B07-C6 批次文件](../docs/v1.0/06-实施执行/batches/B07-C6-heritage_db只读盘点与语料映射预览.md)。

**C6 最小权限账号修正（2026-09-07）**：初版真实库核验使用高权限 root，虽有 session 级 READ ONLY，仍不满足 C6 最小权限前提，故不作为最终真实库证据。经用户授权后，integration 语料源测试改为仅接受独立 `AGENT_CORPUS_DB_*`，并以 `SHOW GRANTS` 断言仅有 `USAGE` 与 `SELECT ON heritage_db.*`；定向真实库门 **4 通过**，完整 integration 门 **116 通过**，canonical 默认门 **1443 通过、1 跳过**。上述命令前后旧 Chroma 均为 22 文件、内容汇总 SHA-256 `b5cfd70b15e0859cd9ee3a73871d1d3b054991433725be9f3dfb9d1af39de179`；未收集 evaluation。

当前验证记录（2026-09-07，B07-C7 canonical LLM Provider 与受控模型调用批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批新增测试**：初版 contract `test_model_provider.py` **119 项**；经 C7 修正批次新增 4 项后为 **123 项**——配置 fail-closed（七键全缺=能力缺席/逐键缺失与空白拒绝/非法值拒绝/错误不回显值/不读旧前缀/无配置 factory fail-closed/timeout 超 Run 级 wall_clock 拒绝/dev_server 不自动启用）、请求安全（header 白名单、payload 已知字段封闭、tool 消息携带 tool_call_id 与完整 immutable arguments、未知响应字段丢弃、数据模型 frozen、非 `ContextOutput`/非 `ToolResult` 不达 provider）、成功与流式（tool_calls 解析/OpenAI SSE 分片聚合/聚合器畸形反例/流式经 RuntimeModel 等价）、失败与取消（8 组 HTTP status→kind/code/retryable 矩阵/固定安全文案不泄露 URL·Key·正文/重试成功与耗尽 delays/非 retryable 零重试/CancelledError 穿透/累计重试受剩余 wall-clock 截止）、适配层（context→system+user/tool 回填+assistant 合成轮/allowed_tools 过滤/interaction 映射）、生命周期（client 所有权/幂等 aclose）——全 MockTransport/ScriptedProvider 零网络；api `test_canonical_model_provider_e2e.py` **10 项**（全 FakeProvider HTTP e2e：授权 context/Transcript/知识 evidence 进入模型输入、跨 Thread 隔离、目录内工具真实执行与越权不执行、interaction+resume、UNAVAILABLE/AUTH_FAILED/重试/取消全链路 SSE 断言）；integration `test_mysql_provider_model_e2e.py` **4 项**（真实授权库 persistent 组合根：成功/失败 error_code 落库固定文案/重试后成功/取消租约释放）。既有同步（非弱化）：`contract/test_errors.py` 词表 18→20（正式规格 §8.2 授权两码）、`api/test_openapi_error_docs.py` 状态码集合经 `api_v1/errors.py` 补 502 后一致。
- **本批实测**：初版定向 contract **119 通过**；修正后 `test_model_provider.py` **123 通过**，工具历史/loop/API/MySQL 定向组合 **148 通过**；api e2e **10 通过**；integration 定向 **4 通过**；错误契约定向 **31 通过**；修正后的 canonical 默认门与 integration 门结果见 B07-C7 §11.5（不得将初版 1572/120 误作本次重跑结果）。逐命令前后旧 Chroma 指纹链式一致（22 文件 / 15,632,462 B / 内容汇总 `8fbb8143…`，与 C5.3 登记口径一致；C6 记录的 `b5cfd70b…` 为不同口径/公式，同 22 文件同字节数，详见 B07-C7 批次文档 §8 说明）。evaluation 未运行（既有边界维持）。
- **边界口径**：全 Mock 零真实模型调用、零 API Key 消耗；默认组合根/dev_server 不自动启用 provider；仅显式 `build_canonical_production_model` 构造。实施细节见[B07-C7 批次文件](../docs/v1.0/06-实施执行/batches/B07-C7-canonicalLLMProvider与受控模型调用.md)。

当前验证记录（2026-09-16，B07-C10 交互式非遗旅行规划批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批新增测试**：contract `test_planning_domain.py` **102 项**（状态机两态启用与未启用态拒绝、受控字段 spec 反例矩阵〔未知字段/非法枚举/超长/类型/范围/来源越界/default 仅限 plan_date〕、手动勾选逐项验证〔伪造 ID/非收藏/不公开/重复整体拒绝〕、偏好三级稳定排序、就绪判定与日期非门槛、卡片目录确定性、引导文本、start gate 稳定缺失项）；api `test_planning_api.py` **45 项**（五端点 owner 隔离、幂等 create-or-get、乐观并发 409、capability 缺席 503、start gate 422/200、跨 Thread/伪造 ID 拒绝）；api `test_django_favorites_provider.py` **32 项**（四头白名单、401/403 映射、9 组畸形 payload fail-closed、actor 交叉断言、快照重建、引导组装器注入/透传）；integration `test_planning_store.py` **13 项**（真实 MySQL：create_or_get/跨用户不插入/owner 校验/FOR UPDATE 复核乐观并发/actor 隔离/迁移账本只读）；Django `backend/heritage_api/tests/test_agent_auth_favorites.py` **11 项**（bridge 401/405〔真实 CsrfViewMiddleware〕/allow-list 投影精确相等/排序/空收藏/用户隔离/敏感字段零泄露/异常脱敏 503，sqlite test_settings）。既有同步：`test_persistence_schema.py`（v6 迁移路径 6 处）、`test_errors.py`（词表 20→23，正式规格 §8.3 授权三码）、`test_canonical_composition.py`（fake 加 planning_store）、`test_dev_server.py`（verify URL 同族派生收藏 bridge + favorites 装配断言）、`test_mysql_corpus_ingestion.py`（v5→v6）、集成 e2e helper `_E2ESession.__exit__` 修复为按 C8 契约走 `aclose()`（C8 遗留缺陷，非本批引入）。
- **本批实测**：canonical 默认门 `unit+component+api+contract` **1764 通过、1 跳过、0 失败**（首轮 17 失败全部为 v6 账本/23 码词表/favorites 装配的预期过时断言，修复 4 个测试文件后二轮全绿，145.31s）；MySQL 集成门 `pytest Agent/tests/integration -q -o log_cli=false` **133 通过**（首轮 6 失败为 C8 遗留 e2e helper 4 项 + corpus v5 时代断言 2 项，修复 2 个文件后全绿，25.30s）；Django 门 `manage.py test heritage_api.tests`（`heritage_project.test_settings` sqlite 内存库）**37 OK**。实施偏差如实记录：两次 Django 测试误以默认 settings（真实 MySQL）运行，Django runner 建销了独立测试库 `test_heritage_db`（业务库 `heritage_db` 零写入，后续 34 表三次核验不变）；官方门结果以正确配置重跑为准。
- **迁移 v6**：`planning_drafts` 表（draft_id PK、thread_id UNIQUE、actor 索引、requirements/manual_preferences/favorite_snapshot JSON、version、created_at/updated_at）为正式前向迁移；空库 `[1,2,3,4,5,6]` 与幂等重放经契约测试断言，真实库升级路径经 corpus 集成用例验证；v1–v5 历史定义零改动。
- **Chroma 持久库零触碰**：测试命令序列前/集成门前/收尾三次采样一致——22 文件、总大小 15,632,462 B、全文件内容汇总 SHA-256 `8fbb8143e64760f410b29a6c6272e95969605363a42b805f1681918d1ee6cabc`；`heritage_db` 表数三次核验 34 表不变。evaluation 未运行（既有边界维持）。
- 实施细节见[B07-C10 批次文件](../docs/v1.0/06-实施执行/batches/B07-C10-交互式非遗旅行规划与受控开始规划.md)。

当前验证记录（2026-09-16，B07-C10.1 规划草稿真实可用性修正批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批新增测试**：Django `test_canonical_proxy.py` 新增 4 项（41 总）——PATCH 经代理转发（method/body/query/allow-list 头精确断言、`Authorization` 不转发）、PUT/DELETE/OPTIONS 仍 405、上游连接失败安全 503 不泄露内部地址与错误原文、未配置服务 URL fail-closed 503；contract `test_planning_domain.py` 新增 10 项选择三态语义与 24 项 proposal 解析器（136 总 = 102+10+24——None=保留/空序列=清空且回落其余收藏层升序收编/非空=全量替换/version 递增/readiness 重算/清空后再勾恢复/空收藏用户空数组；`parse_update_proposals` 覆盖"西安出发/三天/自驾/两个人/家庭/预算中等"等少量中文表达、field_order 按就绪缺失序、冲突/越界/歧义转澄清请求、interests 多值合并、疑问句拦截、日期永不解析、`source=conversation_proposal`/`requires_confirmation=true`、同快照重放逐位一致；api `test_planning_api.py` 新增 6 项清空端到端（61 总——提交 `[]` 清空+回落+刷新一致+expected_version 409+跨用户/伪造 ID fail-closed）+ 10 项 proposals 端点（owner 校验先行、对草稿只读、不写草稿不调模型、澄清问题返回）；integration `test_planning_store.py` 新增 1 项真实 MySQL 清空持久化（apply→update→重读→再 apply→再 update→再重读，快照完全一致，134 总）。
- **本批实测**：canonical 默认门 `unit+component+api+contract` **1814 通过、1 跳过、0 失败**；MySQL 集成门 `pytest Agent/tests/integration -q -o log_cli=false` **134 通过**；Django 门 `manage.py test heritage_api.tests`（`heritage_project.test_settings`）**41 OK**。
- **浏览器真实验证（12 项断言全部通过）**：Django 多线程 WSGI LiveServer（test_settings + 临时文件 sqlite + fixtures 1 用户/3 非遗/2 收藏）+ canonical dev_server 子进程（8010，verify 回调指向 LiveServer，fake 模型工厂）+ playwright 系统 Edge 无头；①规划入口可见/②收藏卡片 2 张/③建草稿 version=1/④**PATCH 8 次全部 200（修复前 405；算式：确认卡×5+勾选×1+choice card×1+取消全部×1，与 version 1→9 一致；C10.1 初稿误记 7 系捕获数组漏计刷新后的取消 PATCH，B07-C10.2 修正）**/⑤填齐条件 ready=True/⑥取消全部勾选刷新后 manual=[]、favorites=['heritage-1','heritage-2']、version=9/⑦a proposal 5 项出现未确认草稿 version 保持 1、⑦b 确认 5 卡 version=6 字段更新/⑧workbench 恢复同一 Thread/Draft/⑨start gate 受控 feature gate 文案/⑩切 tab 规划容器不显示不占高度/⑪Network 48 请求全同源 `/api/v1`、跨域 0、旧 `/api/agent/travel-plan` 0；console 错误 0、page 错误 0。偏差如实记录：登录验证环境无 Redis，改用 Django 真实密码校验建 session 注入 + localStorage 等价注入（session 有效性由 canonical verify 链逐请求检验）；验证后授权库"快照-精准清理"仅删本次新增行（先子后父 drafts→threads）。
- **零污染**：旧 Chroma 22 文件/15,632,462 B 前后指纹一致（全文件按"relpath:size:sha256"行串接汇总 `de052b58…`；与 C10 批次 `8fbb8143…` 为同数据不同汇总公式）；`heritage_db` 34 表前后不变；迁移链 v1–v6 零改动。evaluation 未运行（既有边界维持）。
- 实施细节见[B07-C10 批次文件](../docs/v1.0/06-实施执行/batches/B07-C10-交互式非遗旅行规划与受控开始规划.md)实施记录追加段 B07-C10.1。

当前验证记录（2026-09-16，B07-C10.2 C10.1 验收证据与规划对话入口一致性修正批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批新增测试**：contract `test_frontend_planning_surface.py` **7 项**（前端表面契约：面板无第二自由输入框残留、受控接管 API `proposeFromText`/`hasDraft` 导出、`planning-draft.js` 零 innerHTML/document.write/insertAdjacentHTML、两页 HTML 无 `ph-plan-chat` 且面板容器在、workbench/compact 主输入先 `hasDraft()` 再 `proposeFromText`、三关键 JS 零 `/api/agent/` 引用、CSS 无死样式）；新建 `Agent/tests/e2e/` 目录（`conftest.py` 自动打 `e2e_browser` 标记 + `browser_e2e_support.py` 支撑模块 + `test_browser_planning_e2e.py` 13 项旅程）——`pytest.ini` 注册 `e2e_browser` marker。
- **浏览器 E2E（显式 opt-in）**：`HERITAGE_E2E_BROWSER=1 python -m pytest Agent/tests/e2e -q -o log_cli=false` → **1 passed（13 项断言全 PASS）**；未设环境变量整体 skip（默认收集 1 skipped），默认回归门不依赖浏览器/下载/外部网络、不自动安装包/下载内核。环境：临时文件 sqlite + fixtures（1 用户/3 非遗/2 收藏，收尾删除）+ 多线程 WSGI LiveServer + canonical dev_server 子进程（`AGENT_DEV_MODEL_FACTORY` 指向测试 fake，零真实模型）+ playwright 系统 Edge 无头（`HERITAGE_E2E_BROWSER_CHANNEL` 可覆盖）；授权库"快照-精准清理 + 残留校验"。覆盖：规划入口/收藏卡片/无草稿普通对话（Run=1）/建草稿 v1/主输入→受控 proposal（未确认 version 不变、Run 不增）/逐卡确认 5 PATCH v6/勾选+choice READY/取消全部勾选三态回归/start gate 仅 feature gate（DB plans=0、新增 threads 总 runs=1）/workbench 同一 Thread+主输入 proposals 忽略零写入/切 tab 不占布局/Network 审计（PATCH=8、runs=1、proposals=2、全同源、零 `/api/agent/`）/console+page 错误为零。
- **本批实测**：canonical 默认门 **1821 通过、1 跳过、0 失败**（= C10.1 的 1814 + contract 7，182.71s）；MySQL 集成门 **134 通过**（27.35s）；Django 门 **41 OK**；`git diff --check` 仓库根实跑退出码 0（仅 LF→CRLF 提示；C10.1 终端报告"非 Git 仓库"系在仓库外层目录执行所致，已在批次文档修正）。
- **零污染**：旧 Chroma 22 文件/15,632,462 B 汇总 `de052b58…` 在默认门前/默认门后/E2E 实跑后三次核验一致；`heritage_db` 34 表（只读核验）；迁移链 v1–v6 零改动（git 状态零迁移文件命中）；授权库快照-精准清理 + 残留校验通过。evaluation 未运行（既有边界维持）。
- 实施细节见[B07-C10 批次文件](../docs/v1.0/06-实施执行/batches/B07-C10-交互式非遗旅行规划与受控开始规划.md)实施记录追加段 B07-C10.2。

当前验证记录（2026-09-16，B07-C11-D 非遗旅行规划可扩展架构与能力矩阵设计批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2）：

- **本批新增测试**：contract `test_travel_planning_contracts.py` **76 项**（两级状态词表〔CapabilityState 五态 + InformationStatus 四态〕、LocationRef 精度/来源双状态与坐标成对/范围校验、交通方式开放格式词表与草稿域 travel_mode 对齐〔undecided 不属 KNOWN_TRANSPORT_MODES〕、RouteSummary/WeatherWindow/Snapshot/TransitOption 数据完整性守卫〔confirmed 必须有值、unavailable 不携带编造占位、负值拒绝〕、TradeOffNote 受控四词、候选行程/版本模型复用 core RevisionStatus 全词表参数化、五协议 runtime_checkable 符合性、fake 六类覆盖〔成功/未配置 fail-closed/超时失败/降级/来源字段/错误不泄漏〕、**依赖方向静态扫描**：domain 全目录 AST import 白名单 + env 文本守卫 + travel_planning.py 文本禁令）；新建 `Agent/tests/contract/_travel_planning_fakes.py` 测试替身（FakeRouteProvider ok/timeout/degraded、FakeWeatherProvider、FakeTransitProvider 含不可达路径、FakeItineraryPlanner 构造期注入缺依赖 fail-closed、FakeReportRenderer + 最小候选行程工厂；零网络零密钥，仅测试目录不进 infrastructure）。
- **本批实测**：定向门 `pytest Agent/tests/contract/test_travel_planning_contracts.py -q` **76 通过**（首轮 1 失败系测试用例自身坐标参数错误〔-95 是合法经度〕，修正用例后全绿）；canonical 默认门 `unit+component+api+contract` **1897 通过、1 跳过、0 失败**（= C10.2 的 1821 + contract 76，250.53s）。生产代码仅新增 `Agent/domain/travel_planning.py`（契约层）；组合根、API 层、持久化、Django、前端、迁移链零改动。
- **零污染**：旧 Chroma 22 文件/15,632,462 B 汇总 SHA-256 `de052b58…` 在测试命令前后两次核验一致；`heritage_db` 34 表只读核验前后不变（本批零 DDL/DML）；迁移链 v1–v6 零改动（git 状态零迁移文件命中）；`git diff --check` 退出码 0。evaluation 未运行（既有边界维持）。
- 实施细节见[B07-C11-D 批次文件](../docs/v1.0/06-实施执行/batches/B07-C11-D-非遗旅行规划可扩展架构与能力矩阵.md)与[旅行规划能力矩阵](../docs/v1.0/06-实施执行/旅行规划能力矩阵.md)。

当前验证记录（2026-09-16，B07-C11-D.1 契约安全与地点解析边界修正）：

- `test_travel_planning_contracts.py` 从 **76 项增至 88 项**：新增地点解析协议/结果边界、`unavailable` 路线与交通数值拒绝、能力错误详情白名单与 fake 地点解析成功/不可用反例；定向门 `python -m pytest Agent/tests/contract/test_travel_planning_contracts.py -q -o log_cli=false` 实测 **88 passed**。
- 默认回归门 `python -m pytest Agent/tests/unit Agent/tests/component Agent/tests/api Agent/tests/contract -q -o log_cli=false` 实测 **1909 passed、1 skipped、0 failed**（= C11-D 1897 + D.1 12，216.85s）；收尾两次读取旧 Chroma 均为 22 文件，按路径/大小/内容 SHA-256 的聚合指纹均为 `b5cfd70b…`。
- 本批只调整领域契约与离线 fake，不读取真实 env 值、不访问网络、MySQL、旧 Chroma 或 `heritage_db`；后续真实 provider 接入仍需显式批次。

当前验证记录（2026-09-17，B07-C11-E 真实旅行事实接入、候选路线生成与受控预览，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2）：

- **本批新增测试**：contract `test_travel_provider_adapters.py` **45 项收集**（38 源测试函数含参数化展开：高德 geocoding 0 结果 failed/多候选 pending_confirmation 不任选/单结果 available、route driving 逐段求和与任一段不可达整体 UNAVAILABLE、Open-Meteo 逐日窗口/超预报范围 needs_confirmation/**既有 env 完整端点形态不重复拼接**〔`test_full_endpoint_config_not_double_appended`，真实 smoke 暴露缺陷的防回归〕、`MySqlHeritageLocationReader` 只读 allow-list/列漂移 fail-closed/缺席 ID 不进映射、四 adapter client 所有权与幂等 aclose、import 零副作用）；contract `test_travel_planner_engine.py` **19 项**（确定性引擎：地理排序、每日 ≤4 停靠/≤480 分钟、三级偏好、pending 五词/tradeoff 三词、不可解析不阻塞不静默丢弃）；contract `test_travel_generation.py` **23 项收集**（runner 编排：状态 CAS、取消语义、歧义出发地不任选、provider 失败不伪造成功、emit 边界）；`test_travel_planning_contracts.py` 88→**115 收集**（+27：行程段 source/preference_priority 词表等）；api `test_planning_api.py` 扩展至 **71 收集**（start 词表 CAS/幂等/503 fail-closed、candidate 404 窗口、confirm/discard 状态机与先后顺序）、`test_dev_server.py` 扩展至 **56 收集**（+4 源函数：`_load_dev_travel_generation` 未设/正常/缺 planner、travel_generation 透传）；持久化契约两文件扩展 v7 `run_kind` 与 `generation_runner` 协议注入；E2E ⑨ 重写为真实生成链路（开始生成→生成 Run→候选渲染→确认→DB plans=1/runs=2）。
- **本批实测**：定向门（dev_server+model_provider）**179 passed**；adapter 定向门 **45 passed**；canonical 默认门 `python -m pytest Agent/tests/unit Agent/tests/component Agent/tests/api Agent/tests/contract -q -o log_cli=false` **2060 通过、1 跳过、0 失败**（206.35s；= C11-D.1 的 1909 + 本批 151 收集数〔新文件 45+19+23、契约 +27、扩展文件合计 +37〕；默认门含 weather URL 修复后全量重跑终值）；E2E `HERITAGE_E2E_BROWSER=1` **1 passed、13 项检查全 PASS**，修复前后共 4 次实跑（26.10s/22.88s/21.57s/22.32s）。
- **最小真实 Provider smoke（脱敏、非生产、只读，2026-09-17）**：真实高德 geocoding "西安市"→available/exact/provider 来源/坐标 108.939645,34.343207/歧义候选 0；真实高德 route 西安→华山（固定测试坐标）self_driving→129.4 km/112 min/estimated；真实 Open-Meteo 西安市次日起 3 日→3 逐日窗口全 estimated；heritage_db 只读地点事实 3 条（precision 全 exact，region 延安市/宝鸡市/咸阳市）。过程发现并修复真实缺陷：既有 env `WEATHER_API_URL` 已含完整路径而 adapter 重复拼接 `/forecast` → 404 fail-closed 固定文案（错误边界验证）→ adapter 兼容两种配置形态 + 防回归测试。API Key/URL 值零输出零落账、临时脚本运行后删除、业务库零写入；详见[B07-C11-E 批次文件](../docs/v1.0/06-实施执行/batches/B07-C11-E-真实旅行事实接入候选路线生成与受控预览.md) §5.4。
- **零污染**：旧 Chroma 22 文件/15,632,462 B 聚合指纹 `de052b58…` 在真实 smoke 前/后与收尾三次采样一致（等于历史批次同公式终值）；`heritage_db` 34 表各次只读核验不变（本批零 DDL/DML，v7 仅作用于 canonical 授权库）；迁移链 v1–v6 零改动（git 状态零迁移路径命中）；`git diff --check` 退出码 0（仅既有 CRLF 提示）。evaluation 未运行（既有边界维持）。
- 实施细节见[B07-C11-E 批次文件](../docs/v1.0/06-实施执行/batches/B07-C11-E-真实旅行事实接入候选路线生成与受控预览.md)与[旅行规划能力矩阵](../docs/v1.0/06-实施执行/旅行规划能力矩阵.md)。

当前验证记录（2026-09-17，B07-C11-E/C12.1 旅行事实来源、目的地天气与候选确认原子性修正，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2）：

- **红-绿全程实测**：缺陷 1/2 红门（契约+引擎定向）`pytest Agent/tests/contract/test_travel_planning_contracts.py Agent/tests/contract/test_travel_planner_engine.py -q` **12 failed / 134 passed** → 领域实现后 **146 passed**（相邻 runner/adapter 定向 **195 passed** 零回归）；缺陷 3 红 API `pytest Agent/tests/api/test_planning_api.py -q` **5 failed / 71 passed** → 事务实现后 **76 passed**（contract+api 合门 **1678 passed**）。
- **本批新增测试**：contract `test_travel_planning_contracts.py` 115→**121**（+6：`LocationSource.HERITAGE_DB` 五态、`HeritageProjectLocation` 默认来源、`WeatherWindow` 归属字段、payload v2 source/天气归属往返、v1 payload 天气窗口兼容读取〔空归属重建不丢数据〕）；contract `test_travel_planner_engine.py` 19→**25**（+6：天气逐日首停靠锚点〔北京出发项目断言 fake WeatherProvider 实际收到西安坐标〕、多城市各日归属、单日端到端归属、无日期/空日不查询不编造）；api `test_planning_api.py` 71→**76**（+5：候选响应 `source=heritage_db` 与 `weather` 六键归属、confirm/discard 草稿 CAS 异常与 None 注入故障反例 ×4〔断言零半成功残留 + 失败后重试恢复〕）；integration 新文件 `test_candidate_transitions.py` **9 项**（真实 MySQL：正常 confirm/discard 终态、第二阶段异常整体回滚、CAS None 409+重试成功、双线程并发 confirm 恰一成功、重复/序列冲突 409、payload 落库往返归属不丢；启动断言 `DATABASE()=='heritage_agent_v1'`，清理仅定向 DELETE 本测试创建行）。
- **既有失败修正（非本批缺陷）**：C11-E 引入迁移 v7 后 3 处 schema 断言过期——`test_planning_store.py` 账本锚点 6→7、`test_mysql_corpus_ingestion.py` 空库全链 [1..6]→[1..7] 与增量升级 [5,6]→[5,6,7]（测试名/docstring 同步）；集成门首轮 3 failed 全部由此而来，与本批三缺陷零交集，修正仅为断言与已发布 schema 事实同步，零 schema 变更。
- **本批实测**：integration 门 `pytest Agent/tests/integration -q -o log_cli=false` **143 passed**（含新 9）；canonical 默认门 `python -m pytest Agent/tests/unit Agent/tests/component Agent/tests/api Agent/tests/contract -q -o log_cli=false` **2077 passed、1 skipped、0 failed**（206.53s；= C11-E 2060 + 17〔contracts +6、engine +6、planning_api +5〕）。
- **零污染**：旧 Chroma 22 文件/15,632,462 B 聚合指纹 `de052b58…` 在集成测试前/默认门前/默认门后多次采样一致；`heritage_db` 34 表（默认门前/后各一次只读 information_schema 核验，均含 `heritage_api_heritage`）；零 DDL/DML、零迁移；evaluation 未运行（既有边界维持）。
- 实施细节见[B07-C11-E/C12.1 批次文件](../docs/v1.0/06-实施执行/batches/B07-C11-E-C12.1-旅行事实来源目的地天气与候选确认原子性修正.md)。

当前验证记录（2026-09-17，B07-C13 候选修改、重新生成与最终确认，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2）：

- **本批新增测试**：contract `test_planning_domain.py` 扩展（域层反例 T1–T4：旧直达通道封死、候选期清字段仍 EDIT_REQUESTED+start 422、EDIT_REQUESTED 自环 version+1、APPROVED→DISCARDED 合法）；contract `test_persistent_harness.py` 扩展（内存协调器补偿域、runner 入口快照 CAS、废弃守卫 D-5 收窄语义）；api `test_planning_api.py` 扩展（accept/finalize/discard 三端点、未决项 422 枚举 details、acknowledge 幂等容忍、T5–T14 栅栏/CAS/stale-PATCH 反例）；contract `test_travel_generation.py` 增 `TestC13StartWhitelistIdentity`（词表同源：`routes._START_ALLOWED_STATUSES is travel_generation._START_ENTRY_STATUSES`）；integration `test_candidate_transitions.py` **整文件重写为 C13 语义**（accept/finalize/discard 单事务原子性：第二阶段 failure 整事务回滚、CAS None 409 回滚、双线程并发恰一〔threading.Barrier〕、重复/序列冲突 409、T15 遗留 CONFIRMED fail-closed 三动作全 409+零改写、天气归属落库断言；seed 带偏好来源满足 READY 不变量、授权库名断言、定向 DELETE 清理）；E2E ⑨ 迁移为 T18 全链（修改→EDIT_REQUESTED 横幅+灰显→重新生成→会话内候选对比行→422 未决项知悉 dialog→acknowledge 重试→approved 横幅→最终确认→刷新恢复；DB `plans=1`、`total_runs==3`）、⑩ 改 version 相对断言（C13 状态推进 bump version）、⑫ API 计数（PATCH==9、start==2、accept==1、finalize==1、proposal==3、零旧链路）、⑭ 截图证据 5 张。
- **实施期真 bug 修复**：`candidate_transitions.py` 的 `_cas_draft`/`_advance_revision` 为 staticmethod 时经类名调用实例方法 `_transition_status_in`，首个位置参数被绑为 self（TypeError）——C13 重构引入、先前测试均在更早断言处失败未暴露至此层；改为实例方法经 `self._planning_store`/`self._plan_store` 调用后 MySQL 门全绿。
- **本批实测**：canonical 默认门 `python -m pytest Agent/tests/unit Agent/tests/component Agent/tests/api Agent/tests/contract -q -o log_cli=false` **2116 passed、1 skipped、0 failed**（221.61s）；MySQL 集成门 `python -m pytest Agent/tests/integration -q -o log_cli=false` **148 passed**（= C12.1 的 143 + 集成重写净增 5）；E2E `HERITAGE_E2E_BROWSER=1` **1 passed、14 项检查全 PASS**（含会话内候选对比补实现后的最终证据运行 25.52s）。
- **零污染**：旧 Chroma 22 文件/15,632,462 B 批前/批后两次采样聚合指纹逐字一致（`ef6feaef…`，行 path 含 `Agent\data\chromadb` 前缀写法；文件数/字节数与前批记录一致，哈希差异仅系 path 前缀写法，非内容变化）；`heritage_db` 34 表只读核验不变（含 `heritage_api_heritage`，参数化 information_schema 查询，凭据零输出）；零 DDL（草稿状态 VARCHAR 承载九态）、零迁移、零生产写入；evaluation 未运行（既有边界维持）。
- **视觉验收（§171）**：桌面 1280×800 与窄屏 390×844 截图落盘 `batches/evidence/B07-C13/`（candidate/edit-requested/approved/confirmed 桌面 4 张 + confirmed 窄屏 1 张，full_page），人工复查通过；窄屏个人中心头部金导航溢出为既有缺陷（非本批引入，规划面板本身合格），登记批次文档 §8 待决。
- 实施细节见[B07-C13 批次文件](../docs/v1.0/06-实施执行/batches/B07-C13-候选修改重新生成与最终确认.md)与[旅行规划能力矩阵](../docs/v1.0/06-实施执行/旅行规划能力矩阵.md)。

当前验证记录（2026-09-17，B07-C14 HTML 报告与"我的规划"，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2）：

- **本批新增测试**：contract `test_report_renderer.py` **10 项**（R1 COMMITTED 门、R2 全字段注入模板零未转义标记/零 `src=`/`href=`、R3 RenderedReport 域校验、模板结构/空值克制/元信息转义）；api `test_planning_reports_api.py` **19 项**（R5a 渲染失败补偿/R5b CAS miss 补偿、R7 双 finalize 栅栏、R8 finalize×POST artifacts 同键栅栏、R9 二次 finalize 409、R10 content owner/404/占位、R11 五响应头、R13 列表投影/删除 Thread 排除/畸形行降级/limit 边界、R14 keyset 并列键逐页不漏不重、R15 artifact 三态、R16 契约快照、R19 payload={} 行 200）；integration `test_candidate_transitions.py` 扩展 **4 项**（R4 MySQL 渲染失败整事务回滚零残留、R6 占位升级、R8 barrier 同键竞态、R18 finalize 全链路账目）；integration `test_mysql_persistence.py` +1（v8 列存在/类型/可空）；integration `test_mysql_corpus_ingestion.py` +1（v8 guard 预置列跳过仍落账，scratch 库演练）；Django `test_canonical_proxy.py` +3（R12 网关存活头/XFO SAMEORIGIN）；E2E ⑮⑯⑰ 三检查项（R20 我的规划+iframe 报告标题+收起再展开、R21 confirmed 新标签直出+content GET 全 200、R22 刷新恢复）+ `_evidence_dir_c14` 证据 4 张。
- **实施期修复（账本断言同步教训 C12.1 已有先例）**：v8 加入后 3 处既有 integration 断言仍硬编码 v7 口径（空库全链 [1..7]、增量 [5,6,7]、`MIGRATIONS[-1]==7`）——落账前 MySQL 门重跑暴露 3 failed，已更新为 v8 口径 + 补 guard 分支用例；生产迁移链正确，非生产缺陷。
- **实施期生产修复（3 项，均先红后绿或反例验证）**：`planning_routes._candidate_transitions` 未传 `deps.artifact_service`（InMemory finalize 写入即丢失，R6 同 artifact_id 双引用验证）；`MySqlArtifactStore.request` 补 IntegrityError 捕获+同事务 locking-read 重读（docstring 承诺语义落地，R8 栅栏验证）；`planning-draft.js` finalize 成功回调联动 `PlanningReports.refresh()`（E2E ⑮ 条目出现即验证）。
- **本批实测（落账前逐门重跑）**：canonical 默认门 `python -m pytest Agent/tests/unit Agent/tests/component Agent/tests/api Agent/tests/contract -q -o log_cli=false` **2145 passed、1 skipped、0 failed**（212.54s；= C13 的 2116 + contract 10 + api 19，账目吻合）；MySQL 集成门 `python -m pytest Agent/tests/integration -q -o log_cli=false` **154 passed**（= C13 的 148 + 6）；Django 门 `manage.py test heritage_api.tests`（`heritage_project.test_settings`）**44 OK**（= C10.2 时代的 41 + R12 契约 3）；E2E `HERITAGE_E2E_BROWSER=1` **1 passed、17 项检查全 PASS**（30.82s）。
- **零污染**：旧 Chroma 22 文件/15,632,462 B 批后采样聚合指纹 `ef6feaef…` 与 C13 落账记录逐字一致（行格式 `{path}:{size}:{sha256}`、path 含 `Agent\data\chromadb` 前缀、按路径排序 LF 串接 SHA-256，公式可复现）；`heritage_db` 34 表只读核验不变（含 `heritage_api_heritage`，只读账号参数化 information_schema 查询，凭据零输出）；v8 迁移仅受限加列（`_SKIP_IF_COLUMN_EXISTS` guard），不改写不删除既有数据；错误码 23 零扩展；evaluation 未运行（既有边界维持）。
- **视觉验收（§171）**：`batches/evidence/B07-C14/` 4 张（桌面/窄屏 × 「我的规划」iframe 预览展开态 × confirmed 新标签报告全文），人工复查通过——iframe 内报告标题渲染（P0-2 网关 XFO 修复验证）、窄屏 390px 报告无横向溢出、估算值/待确认标注如实。
- 实施细节见[B07-C14 批次文件](../docs/v1.0/06-实施执行/batches/B07-C14-HTML报告与我的规划.md)与[旅行规划能力矩阵](../docs/v1.0/06-实施执行/旅行规划能力矩阵.md)。

当前验证记录（2026-09-18，B07-C15 交通可达性与路线质量扩展，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2）：

- **本批新增测试（35 项默认门 + 2 项 MySQL 门）**：contract `test_travel_provider_adapters.py` `TestAmapTransitAdapter` **17 项**（R1 公交映射、R2 铁路段→`high_speed_rail`、R3 同方式最短+首现序、R4 无方案显式不可达、R5 上游失败不泄漏、R6 六畸形参数化、R7 429 重试成功/503 耗尽、R8 超时、R9 取消穿透、R10 aclose 幂等不关外部 client、R11 请求参数与 key 不泄漏）+ import 零副作用 AST 参数化 +1（amap_transit_adapter 模块）；contract `test_travel_planner_engine.py` `TestOriginTransitOptions` **9 项**（R12 缺席不查询不落 pending、R13 可用快照原样透传、R14 失败 pending+结构不阻塞、R15 blocked 不查询、R16 不可达取舍 requires_confirmation、R17 undecided 不产出、R18 无同名选项不判定、R19 确定性）；contract `test_travel_planning_contracts.py` **6 项**（R20 v3 往返、R21 v2 兼容、R22 篡改 transit_options fail-closed、R23 非法元素拒绝、R24 词表扩展、R25 transport_unreachable 往返）；api `test_planning_api.py` **2 项**（R27 全字段透出、R28 缺席空列表）；integration `test_candidate_transitions.py` `TestTransitOptionsPersisted` **2 项**（R29 v3 落库往返、R30 v2 行读取兼容）。
- **既有测试同步 4 处**：`test_payload_shape_is_controlled`（version 3/键集合 +transit_options）、`test_tampered_kind_and_version_rejected`（篡改值 4）、`test_planning_reports_api.py` R16 响应键集合（+transit_options，同 C14 artifact 键先例）、确定性逐字段清单（+transit_options）+ `test_v1_payload_weather_windows_still_readable` 降版本模拟删 transit_options 键（如实模拟旧形态）。
- **实施期修复（contract 首轮 4 failed）**：v1 键集合误引入（C12.1 语义下 v1/v2 顶层键集合相同，区别在窗口级字段——修正回 `_CANDIDATE_KEYS_V12` 共用）；正常路径 `_assemble` 漏传 transit_options；新增确定性测试整对象比较改既有逐字段惯例。
- **本批实测（落账前逐门重跑）**：默认门 **2180 passed、1 skipped**（213.42s；= C14 的 2145 + 35，账目吻合）；MySQL 门 **156 passed**（21.76s；= 154 + 2）；Django 门 **44 OK**（3.368s）；E2E `HERITAGE_E2E_BROWSER=1` **1 passed**（27.13s；检查项沿用 C14 ⑴–⑰ 零新增——fake 不注入 transit，缺席路径覆盖）。
- **零触碰**：旧 Chroma 22 文件/15,632,462 B 批后采样聚合指纹 `ef6feaef…` 与 C13/C14 基线逐字一致（口径同 C14：`{path}:{size}:{sha256}` 行、反斜杠相对路径、LF 串接；本批四种行形态枚举重算仅该口径命中，含逐文件内容哈希）；`heritage_db` 34 表只读核验不变；错误码 23 零扩展；零 DDL（零 schema/迁移文件触碰，schema 硬断言随 MySQL 门通过）；evaluation 未运行（既有边界维持）。
- 实施细节见[B07-C15 批次文件](../docs/v1.0/06-实施执行/batches/B07-C15-交通可达性与路线质量扩展.md)与[旅行规划能力矩阵](../docs/v1.0/06-实施执行/旅行规划能力矩阵.md)。

当前验证记录（2026-09-18，B07-C16 对话与生成体验批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批新增测试（默认门 +38）**：contract 流式链（`test_model_provider.py` 流式开关键与 sink 路径、`test_runtime_loop.py` 逐段 content_delta 契约：增量拼接==聚合 content==Transcript 正文/流式步无整块重复/失败归一不伪成功/"0" 关闭回落单条整块）+ 生成终止帧与活动发现（`test_persistent_harness.py`：done/error 终止帧在 finalize 前/停放 waiting 取消补投影 RUN_CANCELLED/`TestFindActiveRun`）+ 生成 Run PROGRESS 4 段（`test_travel_generation.py`：阶段文案按序/payload allow-list/无百分比）+ api（`test_planning_api.py` `TestCandidateAuditTrail` 3 项：三动作各留一条 append-only 记录/失败零记录/plan_id 携带；活动 Run 端点 owner 边界与形态）+ SSE replay 含终止帧 + contract `test_persistence_schema.py` v9 路径 + **前端表面契约静态断言 8 项**（`test_frontend_planning_surface.py`：三 JS EventSource 化+lastEventId 去重+runs/active/无 getReader、终态 Transcript 校准、两页四处取消入口+hidden 兜底、profile 旧栈退役（HTML 无旧脚本/planTravelBtn/进度 DOM，JS 无退役符号）、无百分比伪造、固定文案词表、流式气泡样式对齐）。
- **既有测试同步**：`test_planning_store.py` 与 `test_mysql_corpus_ingestion.py` 迁移账本断言 v8→v9（与 C14 同步 v8 先例一致；v8 guard 用例语义保留）；`test_mysql_persistent_harness.py` 跨实例取消序列 2 项因终止帧语义修正而回归（见下）。
- **实施期修复（MySQL 门首轮 6 failed）**：①跨实例执行中取消的终止帧补投影造成双帧乱序（`[TOOL_CALL, ERROR(补), TOOL_RESULT, ERROR(loop)]`）——修正为仅停放 waiting Run 补投影（无原执行循环、补投影是唯一终止帧来源），跨实例执行中由原循环在取消检查点投影（既有语义不变）；②迁移账本断言 v8→v9 同步；③e2e ⑳ `wait_for_selector` 默认等可见与按钮正确隐藏态冲突，改 `state="attached"`。
- **本批实测（落账前逐门重跑）**：默认门 **2218 passed、1 skipped**（213.92s；= C15 的 2180 + 38，账目吻合）；MySQL 门 **156 passed**（22.36s）；Django 门 **44 OK**（3.365s）；E2E `HERITAGE_E2E_BROWSER=1` **1 passed**（28.68s；20 检查项含 C16 ⑧旧栈退役/⑲流式与恢复请求/⑳取消入口终态隐藏，截图落 `batches/evidence/B07-C16/` 桌面+窄屏）。
- **零触碰**：旧 Chroma 22 文件/15,632,462 B 批后采样聚合指纹 `ef6feaef…` 与 C13/C14/C15 基线逐字一致（口径同 C15）；`heritage_db` 34 表只读核验不变；错误码 23 零扩展；canonical schema 账本 1→9（v9 `candidate_audit` 建表，D-5 计划内承接，仅 CREATE TABLE 前向安全；**非 heritage_db DDL**，业务库零 DDL）；evaluation 未运行（既有边界维持）。
- 实施细节见[B07-C16 批次文件](../docs/v1.0/06-实施执行/batches/B07-C16-对话与生成体验.md)。

当前验证记录（2026-09-18，B07-C17 旅行资料与检索治理批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批新增测试（默认门 +38）**：contract `test_corpus_governance.py` **22 项**（unpublish 5：删指针不删 revision/下架后装配能力缺席/无指针拒绝同一固定文案/expected 不匹配拒绝/并发 publish 指针存活；reindex 8：重建保持 ready、`test_reindex_publish_race_closed_by_cas_first`（remover 同步闭包内嵌套断言"删除点处状态必已 indexing 且并发 publish 被拒"——CAS 先行反例）、发布互斥回退 ready、hash 篡改拒绝、未注入 remover fail-closed、失败落 failed（无 ready/无指针/同清单导入新建）、`FailReindexFinalization` 拦截**重建期全部** indexing→(ready|failed) 逼出"需人工恢复"镜像文案+悬挂 indexing 再重建拒绝、count 对账不一致落 failed；evaluation 7：healthy（共享真实索引+冒烟）/零写入快照逐位一致/缺失 collection unavailable 且工厂零构造/count 不一致 degraded/冒烟失败 degraded/非 ready unavailable/未知 revision 拒绝；count 协议 2：InMemory/Chroma 双实现 add 后 count 一致）+ contract `test_source_projection.py` **8 项**（白名单逐键精确/泄露面 blocked（provenance 防御性塞满业务库内部键+future_key 零出现）/缺席字段省略非 null/空输入 None/条数上限截断/store→SSE 帧往返/EventType 注册/上限参数化）+ api `test_knowledge_api.py` **+2**（HTTP SSE 流恰一条 sources 帧、payload 键集恰为白名单五键；零命中无帧）+ contract `test_frontend_sources_surface.py` **5 项**（sources 监听注册/零 innerHTML/无 score·doc_id·chunk_id 内部定位字段/生成 Run 链不加死监听/CSS 存在且空容器隐藏）。
- **既有测试同步**：`test_events.py` EventType 词表 10→11（唯一整词表锁定点，预期内破坏）；`test_mysql_corpus_ingestion.py` +1（MySQL unpublish CAS：expected 不匹配拒绝指针不动/匹配删除/指针不存在拒绝/revision 行不动）。
- **实施期修正（实现期关键发现）**：①投影时点——初版置于 `loop.run` 返回后，实测 `done` 终帧由 `ControlledLoop.run` 内部发出、SSE 见 done 即止，晚于 done 的 sources 帧**已持久化但永远不可见**（诊断复现 event_id=3 sources 落库而流中无帧）；修正为 `_prepare_binding` 返回后、模型步前 emit（sources 先于 content_delta/done，UI 语义"引用来源→正文"成立）；②前端"三链监听"修正为**单链**：sources 仅会话 Run 投影，planning-draft/compact-planning 订阅的是生成 Run，为其注册监听是死代码；③测试替身三处：`_make_service` 包装 remover"调用后使工厂缓存失效"模拟 Chroma 删后重建得空语义（初版闭包捕获被重绑定变量自递归 RecursionError）、healthy 用例与导入流程共享同一真实索引（FactorySpy 空索引 count 对账必 degraded）、non-ready 用例改不同清单造 draft（`create_revision` 同 hash 幂等返回既有 ready）；④MySQL unpublish 用例初版漏 `publish(rev_b)`，expected 恰与指针匹配"应拒未拒"——修正测试顺序。
- **本批实测（落账前逐门重跑）**：默认门 **2256 passed、1 skipped**（214.87s；= C16 的 2218 + 38，账目吻合）；MySQL 门 **2413 passed、1 skipped**（integration 157 = 156 + 1）；Django 门 **44 OK**（3.353s）；E2E `HERITAGE_E2E_BROWSER=1` **1 passed**（28.76s；20 检查项沿用）。
- **零触碰**：旧 Chroma 22 文件/15,632,462 B 批后采样聚合指纹 `ef6feaef772a143264b23e7ea3ba4b8873bdefc337ccbf21c9622f7f4d105f07` 与 C13–C16 基线逐字一致（口径同 C16）；`heritage_db` 34 表只读核验不变（含 `heritage_api_heritage`）；错误码 23 零扩展；迁移账本止于 v9（本批零 DDL、`schema.py` 未触碰）；无新 env 键（评估/投影全部显式注入）；真实语料导入维持 fail-closed（`manifest_bytes=None`）。
- 实施细节见[B07-C17 批次文件](../docs/v1.0/06-实施执行/batches/B07-C17-旅行资料与检索治理.md)。

当前验证记录（2026-09-18，B07-C18 前端产品收敛与浏览器验收批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批新增测试（默认门 +11）**：contract `test_frontend_rendering_safety.py` **6 项新建**（两页引入本地 sanitizer.js / 两活跃 marked 站点必经 `Sanitizer.sanitizeRichHTML` 含逐行裸 marked→innerHTML 黑名单（正则兼容跨行调用）/ Sanitizer 缺失 textContent 降级守卫 / renderCandidate transit_options 三字段与「交通可达性信息待生成」占位 / MODE_LABELS 五键对齐 KNOWN_TRANSPORT_MODES / 折叠函数+切换文案+`.is-collapsed` 样式两入口）+ contract `test_frontend_planning_surface.py` **+5**（proposeFromText 三态语义 handled:false×2+keepInput / createDraftAndPropose 组合链顺序 / hasSelections 导出 / profile 死多选三文件零残留 / 双入口 Thread 口径三件套）。
- **E2E 扩展**：主旅程 ⑨ 追加㉓（transit_options 占位确定性断言）+ 新增独立测试 `test_browser_c18_frontend_convergence` **5 record**（㉑/㉒ workbench XSS 往返与 marked `<p>` 渲染、㉔ 折叠样式随页加载确定性子集、㉒b profile XSS、㉕ 专用 Thread 勾选→说话组合链（API 建 Thread+`?thread=` 入口+草稿绑定断言）、⑬b console/page 零错误）；测试自身缺陷迭代 3 处（等待旧消息→等输入可用 / 裸 fetch 缺 CSRF→补 X-CSRFToken / 流式占位节点误判→`:not(.is-streaming)`）如实登记批次 §8。
- **本批实测（落账前逐门重跑）**：默认门 **2267 passed、1 skipped**（247.76s；= C17 的 2256 + 11，账目吻合）；MySQL 门 **2424 passed、1 skipped**；Django 门 **44 OK**；E2E `HERITAGE_E2E_BROWSER=1` **2 passed**（29.54s；主旅程 20 检查项 + C18 独立 5 项）。观察登记：连续高频全量跑下主旅程偶发 ⑨ 生成等待超时（8/20 连锁、PATCH 计数差 1），冷却后单跑与常规全量稳定通过——负载相关非代码回归。
- **零触碰**：旧 Chroma 22 文件/15,632,462 B 批后采样聚合指纹 `ef6feaef772a143264b23e7ea3ba4b8873bdefc337ccbf21c9622f7f4d105f07` 与 C13–C17 基线逐字一致（C13 口径）；`heritage_db` 34 表只读核验不变；错误码 23 零扩展；迁移账本 [1..9] 止于 v9（本批零 DDL）；无新 env 键（本批修改清单仅前端 JS/HTML/CSS+测试+文档）。15 个前端死文件删除前整文件备份至 `batches/evidence/B07-C18/archive/`（可逆）。
- 实施细节见[B07-C18 批次文件](../docs/v1.0/06-实施执行/batches/B07-C18-前端产品收敛与浏览器验收.md)。

当前验证记录（2026-09-19，B07-C19 前端交互重构与卡片问答化批次，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批新增/改造测试（本批新增契约 13 项）**：contract `test_frontend_planning_surface.py` 追加 C19 段（profile 纯对话化 / 工作台独立整页 / 无 `calc(100vh - Npx)` 外壳高度假设 / 一次一张队列渲染 / 草稿条条件渲染 / 入口复用幂等建草稿 / 不加载站点外壳样式表 / 无 fallback 自定义属性闭合）+ profile 版式三项（内容盒等高、标签页内滚、简略区去视口高度）+ 缺陷回归两项（验证码加载器先判 `response.ok` 再 `json()`、错误页前缀目标存在）。
- **E2E 主旅程整文件重写**（`test_browser_planning_e2e.py`，主旅程 13 检查项 + 独立渲染安全测试 4 项）：检查对象由「面板 DOM 结构」改为「卡片入流 + 一次一张 + 草稿条条件渲染 + 工作台独立整页 + profile 无面板」；C18 旧入口断言随 D-1 退役、㉔ 折叠断言随 D-7 撤销；⑪ 的 Run 计数口径纠正为「客户端 Run POST 恰 1，生成 Run 由服务端在 `POST /planning/drafts/{id}/start` 内部创建，总数在 DB 层断言 = 3」。测试侧缺陷迭代 5 处如实登记批次 §8（`time.sleep` 不派发 Playwright 事件致计数恒少记 → `settle()` 助手 / 草稿条折叠态下生成按钮不可见 / 欢迎卡随消息隐藏须经「新建对话」回空态 / lazy iframe 需先 `scroll_into_view` 且选择器按新宿主 `.workbench-reports` 改正 / Run 计数口径）。
- **本批实测**：默认门 **2285 passed、1 skipped**（202.55s；较 C18.1 落账的 2269 净差 +16，本批新增契约 13 项，剩余 +3 属早期批次未逐项记账用例、未臆断）；MySQL 门 **2442 passed、1 skipped**（212.65s；较 C18 落账的 2424 净差 +18，integration 用例数不变）；Django 门 **44 OK**（3.414s）；E2E `HERITAGE_E2E_BROWSER=1` **1 failed 1 passed**（18.6s；主旅程 12/13 项 PASS，⑩ 为待裁定缺陷项显式报红；渲染安全 4/4 PASS）。连续三轮结果一致。
- **零触碰**：旧 Chroma 22 文件/15,632,462 B 聚合指纹 `ef6feaef772a143264b23e7ea3ba4b8873bdefc337ccbf21c9622f7f4d105f07` 与 C13–C18 基线逐字一致（C13 口径）；`heritage_db` 34 表只读核验不变；错误码 23 零扩展；迁移账本 [1..9] 止于 v9（本批零 DDL）；无新 env 键（本批修改清单仅前端 JS/HTML/CSS+E2E 测试+文档）。
- **待裁定（E2E ⑩ 报红项）**：`confirmed` 终态草稿刷新后仍重建「收藏多选卡」——`state.favoritesAnswered` 只存前端内存、`questionQueue()` 无终态守卫、服务端不记录该状态。改断言还是改实现方向相反，见批次 §10.1。
- 实施细节见[B07-C19 批次文件](../docs/v1.0/06-实施执行/batches/B07-C19-前端交互重构与卡片问答化.md)。

当前验证记录（2026-09-19，B07-C19.1 前端验收交互与视觉收尾修正，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2）：

- **纯前端修正**（对话列限宽 860px、规划卡占满列、草稿条缺失项改标签行去重复、收藏卡由图片网格改对话式选项条、profile 历史栏开关与收起态新建入口、滚动条全站统一细款、可点元素补按下态、用户消息乐观插入、发送与"取消生成"合并为同一颗三态按钮），**未新增 Python 用例**。
- **本批实测**：默认门 **2285 passed、1 skipped**（与 C19 持平，零回归）；E2E 主旅程 **12/13** + 渲染安全 **4/4**（12/13 的失败项即 C19 登记的 ⑩ 待裁定项）。
- **未验证范围**：滚动条经典渲染路径（headless Edge 强制 overlay，只能确证计算值为 thin）。
- 实施细节见[B07-C19.1 批次文件](../docs/v1.0/06-实施执行/batches/B07-C19.1-前端验收交互与视觉收尾修正.md)。

当前验证记录（2026-09-19，B07-C20 行程内容补全与报告查看重塑，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批为契约级**：候选 payload **v4**（顶层 `profiles`、行程日 `theme`/`blocks`，v1–v3 兼容读）、`HeritageProjectProfile`/`ItineraryTimeBlock` 值对象、`validate_media_path` 站内媒体路径白名单、`HeritageProfileReader` 协议、两个新 adapter、引擎知识库补足与单日时间轴、报告时间轴/当日总览/「项目详解」段；**报告安全契约的唯一例外**：`img src` 放行站内 `/media/`（领域层 + 渲染层正则双重收紧，CSP 增 `img-src 'self'`）。
- **本批实测**：默认门 **2297 passed、1 skipped**（较 C19.1 的 2285 净 +12）；E2E `HERITAGE_E2E_BROWSER=1` **1 failed 1 passed**（主旅程 12/13 + 渲染安全 4/4）。
- **已知上游问题（非本批缺陷）**：高德逐段路线间歇整段失败（同输入两次一次 0 分钟一次 None），行为正确（记 `unavailable` + 待确认项）但观感会出现某段无行车时间。
- 实施细节见[B07-C20 批次文件](../docs/v1.0/06-实施执行/batches/B07-C20-行程内容补全与报告查看重塑.md)。

当前验证记录（2026-09-19，B07-C21 地点消歧与 AI 叙述层，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批为契约级**：候选 payload **v5**（顶层 `narration`，v1–v4 兼容读）、`location_disambiguation` 确定性打分 + `ModelLocationArbiter` + `ModelTextCompleter`/`ModelItineraryNarrator`、**空行程双闸**（accept/finalize 拒收 `days` 为空的候选）。同日第二轮修复两个致命缺陷：**裸市名省份缺陷**（`infocode=30001` 归 **FAILED** 而非能力故障）与**叙述层解码延迟 vs 非流式超时**（改用 `stream()` 直通）。
- **本批实测**：默认门 **2381 passed、1 skipped**（较 C20 的 2297 净 +84）；E2E **1 failed 1 passed**（主旅程 12/13 + 渲染安全 4/4）；真实冒烟双流程 **18/18** 全过。
- 实施细节见[B07-C21 批次文件](../docs/v1.0/06-实施执行/batches/B07-C21-地点消歧与AI叙述层.md)。

当前验证记录（2026-09-20，B07-C23 执行层 LangGraph 归位与 durable interrupt 恢复，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批替换执行层骨架**：StateGraph 取代循环骨架、`interrupt` 放零副作用 `ask_user` 节点、MySQL runs = 生命周期真相 / SQLite checkpoint = 执行现场、删除 `_resume_loop` 与 `initial_tool_results` 两处替身。契约层新增 `contract/test_langgraph_loop.py`。
- **本批实测**：默认门 **2399 passed、1 skipped**（较 C21 的 2381 净 +18）；MySQL 集成 **28 passed**（该次记录未注明是整门还是定向，如实保留原始口径）；E2E 主旅程 **12/13**；真实冒烟"挂起→杀进程→新进程 resume" **PASS**。
- **三个实测坑（已固化为契约断言）**：LangGraph 只在参数标注 `RunnableConfig` 时注入 config；墙钟语义是**活动执行时间**、挂起等待须在 resume 时顺延扣除；`LoopGraphState` 未声明键被**静默丢弃**。
- **部署前提**：必须配 `AGENT_CHECKPOINT_DB`，未配置时退化为实例级内存现场。**"执行中 Run 的跨进程继续执行"仍未实现**。
- 实施细节见[B07-C23 批次文件](../docs/v1.0/06-实施执行/batches/B07-C23-执行层LangGraph归位与durable-interrupt恢复.md)。

当前验证记录（2026-09-21，B07-C22 规划交互 Agent 工具化：一期 / 二期 / 二期收口，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **一期为纯前端零服务端语义变化**（用户消息防护、入口 chip 三态、composer 附属固定层、快照 2s 轮询**只做版本比对**、重新生成按钮独占、generating 时候选动作条整体隐藏）。
- **二期为契约级工具通电**：`_extract_ask_user` 拦截 `ask_user` → `ModelInteractionRequest`（命中即不执行、**不进 tool_step**）、新增 `update_draft` 工具、ToolExecutor 显式 `actor_user_id` 形参注入（**模型伪造不了身份**）、`runs/active` 投影 `pending_interaction` 与 `run_kind`；新增 `contract/test_agent_tools.py`。
- **二期收口**按用户裁定"加终态守卫 → 改实现"：`TERMINAL_DRAFT_STATUSES` 按服务端终态收口，随即暴露第二层既有缺陷——插桩证实 `.ph-plan-candidate-confirmed` **已渲染但 hidden**，七轮红都停在第一层断言从未走到；同处死断言修正（`查看报告` 是 `<button>` 非 `<a>`）；运行预算 `AGENT_RUN_TOKEN_BUDGET` 8192→32768。
- **本批实测**：一期默认门 **2399 passed、1 skipped**（与 C23 持平）、契约门 **1569**、E2E 主旅程 12/13；二期默认门 **2424 passed、1 skipped**（净 +25）、E2E **3 passed**；收口默认门 **2424 passed、1 skipped**（224.53s，零回归）、E2E **3 passed = 主旅程 13/13 首次全绿 + 渲染安全 4/4 + 交互旅程 4/4**。
- 真实 qwen 冒烟 5/5，并抓出真 bug：`ModelToolCall` 经 `freeze_immutable_value` 递归冻结 arguments 后 `validate_model_call_result` 只做顶层浅转换 → 嵌套 `mappingproxy` 不可 `json.dumps` → 被归一为 `TOOL_CALL_INVALID`。
- 实施细节见[B07-C22 批次文件](../docs/v1.0/06-实施执行/batches/B07-C22-规划交互Agent工具化-设计方案.md) §9、§10。

当前验证记录（2026-09-21，B07-C24 规划自发起与 `start_planning` 工具，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批为契约级**：`runtime/tools.py` 注入泛化（`_INJECTABLE_PARAMS` 按显式形参注入）、`graph_loop` 透传、新增 `start_planning` 描述符与工具（复用 `create_draft` + 幂等 `create_or_get`）、新增 `render_no_draft_guidance`、composition 零草稿分支改给引导、`dev_server` 目录与两处执行器。**边界**：自主只到"建草稿 + 收集条件"，生成仍须用户点击；后台 Run 内没有 HTTP request，故建的是无偏好快照空草稿（**不伪造偏好**）。
- **本批实测**：默认门 **2439 passed、1 skipped**（较 C22 收口净 +15）；E2E **3 passed**。
- **重大踩坑（测试环境）**：`conftest.py` autouse `mock_env` 注入 `LLM_API_KEY=test-key`，子进程继承后经"进程环境优先"令 `.env` 真实凭据被占位值顶替 → 上游 401 → Run 秒级 failed，**外观与配置错误无法区分**。
- 实施细节见[B07-C24 批次文件](../docs/v1.0/06-实施执行/batches/B07-C24-规划自发起与start_planning工具.md)。

当前验证记录（2026-09-22，B07-C25 环境配置单文件化 + conftest 污染修正，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批含两处与本文件直接相关的测试环境修正**：①`conftest.py` 删除 `LLM_API_KEY` 注入；②两个 loader 单文件化并**整体移除 `${NAME}` 引用展开**（引用是 C24 实证的污染通道）；`Agent/.env.example` 成为唯一模板，删 4 个 canonical 文件。**no-fallback 语义不变：键名隔离，不是文件隔离**。
- **本批实测**：默认门 **2440 passed、1 skipped**（净 +1）、MySQL 集成 **157 passed**、Django **44 OK**、E2E **3 passed**。
- **重大踩坑**：旧栈 `Agent/config/settings.py` 在**模块 import 时** `load_dotenv`，把文件里进程环境缺失的键写入进程环境 → 单文件化后任何 import 旧栈 settings 的测试都在**收集期**把 canonical 真实键泄漏进 pytest 进程。**凡依赖"进程环境干净"的测试，必须对写入的每个键 `delenv` 自隔离。**
- **凭据暴露记录**：默认门失败断言的 pytest diff 曾把凭据**完整值**带进本地会话日志（仓库无该值）。教训：**涉密键断言只能断长度/指纹，绝不能断值**。
- 实施细节见[B07-C25 批次文件](../docs/v1.0/06-实施执行/batches/B07-C25-环境配置单文件化.md)。

当前验证记录（2026-09-26，B07-C26 多轮问答上下文与草稿写入（含 C27），Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批改动落在契约层两个文件**：`contract/test_model_provider.py`（问答历史随 resume 的构造）与 `contract/test_langgraph_loop.py`（角色与顺序）。
- **实测依次暴露三个缺陷**：**C26a** 问答历史随 resume 丢失（`ask_user` 返回 `{user_input: answer}` 覆盖原输入 → 第 2 轮起模型看不到此前答案 →"出发城市"连问 3 次撞步数上限）；**C26b** 修 C26a 时把角色与顺序写反（question 是助手问却标 `user`，原始输入整个丢失）；**C27** 重复追问的真正主因是**提示词自相矛盾**（规则 8 说 `update_draft`"仅在用户明确表达变更意图时"调用，而用户的**回答**不算变更意图 → 草稿从不写入 → system 每轮宣告该条件缺失 → 再问一遍）。
- **运行预算按最坏情况重定**（steps 6→20、tool_rounds 4→12、wall 180→450、token 32768→65536、LLM timeout 60→120）——中间取较小一档被 `run7` 证明同样 3 轮仍撞 10 步上限。
- **本批实测**：默认门 **2444 passed、1 skipped**（较 C25 净 +4）、MySQL **157 passed**、Django **44 OK**、E2E **3 passed**。
- **可复用教训**：诊断"模型为什么不照做"**必须看它实际收到的消息**（挂钩 `_build_call_request` 探针，成本极低收益极大）；**真实模型行为方差极大**（同一输入九次采样交互轮数为 3/3/1/4/2/0/3/3/2，单次判定无意义）。
- 实施细节见[B07-C26 批次文件](../docs/v1.0/06-实施执行/batches/B07-C26-多轮问答上下文与草稿写入.md)。

当前验证记录（2026-09-26，B07-C28 交互答案的服务端落库，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批为 API 契约级**：`ask_user` 描述符渲染受控字段清单 + 加**可选** `field` 参数；resume 端点在 `harness.resume_interaction` **之前**经 `resolve_field_answer` 写草稿；`FIELD_ANSWER_FIELDS` 由三张受控表**推导**（不手工维护），同一常量也是 `resolve_field_answer` 的准入判断，**两端不可能脱节**。相关契约文件：`contract/test_planning_interaction.py`、`contract/test_agent_tools.py`。
- **落点唯一性**：写入需同时拿到草稿 store + thread_id + actor，**只有 api_v1 resume 端点层三者齐备**；**不能在 `ask_user` 节点写**（该节点首次到达即 `interrupt()` 抛出、resume 时从头重跑，会双写）。**降级是核心约定**：resume 是主操作、草稿写入是增强，未装配/抛错/未声明 field/不可解析/无草稿一律"不写且不抛"。
- **真机实测暴露的洞（本批最重要）**：首版只收纯数字 → **必填字段 `travel_days` 全部写不进草稿**（模型 3/3 次给的都是"3天"这类），**比改前更糟**；双向修复为剥**已声明的**单位（剥完仍要求纯数字，故"3天左右"照旧拒绝——**去单位不是猜区间**）+ 描述符要求纯数字。
- **本批实测**：默认门 **2503 passed、1 skipped**（开工前基线 2468，净 **+35**，其中含 3 例**同源守卫**——描述符承诺 vs 服务端接受集）、MySQL **157 passed**、Django **44 OK**、E2E **3 passed**。
- **未验证范围**：最后一版描述符改动**未做真机验证**（该次运行被权限拦截，如实登记不绕过）；多轮真实 Run 的端到端测量未做。
- 实施细节见[B07-C28 批次文件](../docs/v1.0/06-实施执行/batches/B07-C28-交互答案的服务端落库.md)。

当前验证记录（2026-09-26，B07-C29 报告视觉重做与交互放行，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2）：

- **本批为安全契约级，推翻两条此前锁定的约束**：报告预览 iframe 由 `sandbox=""`（零脚本执行，代价是报告内一切交互失效）改为 **`sandbox="allow-scripts"`（刻意不带 `allow-same-origin`）**；CSP 在既有 `default-src 'none'; style-src 'unsafe-inline'` 之外增加 **`script-src 'sha256-<hash>'`**、只放行内容哈希命中的那一段固定报告脚本、**不使用 `unsafe-inline`**。哈希由固定脚本文本在服务端**派生**（单一真相源，手写常量会在脚本文本改动时静默失配，而最容易的"修法"就是退回 `unsafe-inline`）。
- **报告脚本的独立断言（第二道防线）**：不得读写 localStorage/sessionStorage、不得触碰 `document.cookie`（sandbox 已切断同源）。
- **本批实测**：**当批门数字未留存**（跨会话区间）。本批触碰的契约文件为 `contract/test_report_renderer.py`、`api/test_planning_reports_api.py`（均 2026-09-26 18:52–19:13 时段）。本区间前默认门基线为 **2444（C26 终态）**，区间末为 **2851（C36 开工前）**——C29–C35 的增量已发生但未逐批保留数字，如实登记不补算。
- **遗留**：9 个旧业务工具未迁移、勾选态仅存内存。
- 实施细节见[B07-C29 批次文件](../docs/v1.0/06-实施执行/batches/B07-C29-报告视觉重做与交互放行.md)。

当前验证记录（2026-09-26，B07-C30 报告面板可拖动与草稿快照卡片化，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2）：

- **本批处理用户验收反馈的"中间可左右拖动"与"右侧草稿全是文字"两条**：面板三态结构与列表位置保持不变，草稿快照由纯文字改卡片化。
- **本批实测**：**当批门数字未留存**（跨会话区间）；相邻可比数字见 C29 条与 C32 条。本批未新增 Python 用例。
- **E2E 教训**：**大面积失败（而非单条断言）先查端口占用与残留进程**，别先怀疑改动。
- **遗留**：侧栏宽度仍不可拖、900px 视口下对话列仍只有 268px、候选卡与报告统计卡仍是两套 CSS。
- 实施细节见[B07-C30 批次文件](../docs/v1.0/06-实施执行/batches/B07-C30-报告面板可拖动与草稿快照卡片化.md)。

当前验证记录（2026-09-26，B07-C31 候选明细归右栏，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2）：

- **用户主导的纯前端改版**，触发理由原话意即"右栏只有数字摘要，用户在那里点确认等于**盲签**"。新增 `buildCandidateBox()`——**只依赖 `state`、不读任何 `nodes.*`**，把"画什么"与"画在哪"解耦；右栏快照挂载**完整候选明细**、候选一动即重画（否则用户对着**废稿**点确认）；候选就绪自动掀开右栏；会话头部右侧加右栏开关；候选动作按钮**不随明细走**。
- **本批新增前端表面契约用例**：`contract/test_frontend_planning_surface.py` 新增候选块构造与挂载点解耦断言、候选就绪掀开右栏断言；`contract/test_frontend_rendering_safety.py` 的候选块构造断言随 `buildCandidateBox` 迁移。
- **本批实测**：**当批门数字未留存**（跨会话区间）；本批为纯前端 + 契约用例，Python 用例数净变化未逐项记账。E2E 定位器因同一份候选块出现两处而触发 Playwright strict 报错，按语义收窄（**非缺陷**）。
- 实施细节见[B07-C31 批次文件](../docs/v1.0/06-实施执行/batches/B07-C31-候选人明细归右栏.md)。

当前验证记录（2026-09-26，B07-C32 撤除草稿条、草稿界面只在右栏快照，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2）：

- **撤干净，不只是藏起来**：本批踩到的正是残留副作用——候选读取原先以草稿条内的候选容器**兼作守卫**，容器一消失 `loadCandidate` 恒 `null` 提前返回，**候选数据根本不去拉**，右栏永远停在"没有候选"；撤条同时把守卫从 DOM 容器改为 `state`。新增 `renderDraftState()` 汇聚显隐；`DRAFT_PANEL_NAME` 由"规划草稿"改**"规划快照"**并同步注入模型的 UI 可点入口清单。
- **本批最值得记的一条（测试方法论）**：UI 文案守卫 `test_planning_ui_affordance_names_match_frontend` 原先断言在 **HTML 文本**上，撤条后页面上那个名字已经没了、守卫却**仍然全绿**——因为 HTML 里一句**注释**还写着"规划草稿条"。处置是把断言改打在 **JS 运行时会写入标题的字面量**上。一般化：**凡"契约要求两处字面量一致"的守卫，必须断言在真正生效的那一处（运行时代码路径）**，不能断言在任何出现该字符串的地方（含注释、文档、死代码）。
- **本批新增/调整测试**：`contract/test_frontend_planning_surface.py` 新增"草稿界面只存在于右栏快照"用例；`contract/test_planning_domain.py` UI 文案守卫断言收紧；`e2e/test_browser_planning_e2e.py` 候选内容定位器收窄至 `#report-panel-snapshot`、断言草稿条不存在、截图基线 `c19-desktop-bar-expanded.png` 随撤条作废。
- **本批实测**：**当批门数字未留存**（跨会话区间）。可确认的相邻数字：本区间前基线 **2851 passed, 1 skipped**；C36 收口终态 **2890 passed, 1 skipped**。本批为前端 + 文案，Python 用例数净变化为 0（新增 1 条前端契约用例，未减少）。
- 实施细节见[B07-C32 批次文件](../docs/v1.0/06-实施执行/batches/B07-C32-草稿界面迁右栏快照.md)。

当前验证记录（2026-09-27，B07-C33 模型侧只读查询工具，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批为契约级**：新增 `HeritageQueryReader` 协议 + `MySqlHeritageQuerySource`（heritage_db 只读 allow-list）与工具 `query_heritage` / `query_nearby`。**三种"没有"必须分开说**：①能力未装配 → 结构化错误（模型据此**不回答**而不编造）；②无匹配 → `count=0` **成功**；③有结果但缺坐标/候选池有界 → 成功 + `distance_available=false`/`candidates_considered`/`note` 如实标注。
- **本批新增测试**：`contract/test_heritage_query_source.py`、`contract/test_heritage_tools.py`（新增），另 `contract/test_travel_planner_engine.py`、`api/test_dev_server.py` 同步（工具目录与执行器注册）。
- **本批实测**：**当批门数字未留存**（跨会话区间）。相邻可比数字：本区间前基线 **2851 passed, 1 skipped**、区间末 **2890 passed, 1 skipped**（C36）。本批测试**全部离线**（heritage_db 只读源为惰性构造）。
- **关键约束（已固化为断言）**：截断发生在呈现层（单字段 160 字并逐字报告 `truncated_fields`）；距离一律标 `distance_kind=straight_line_km`，**不得呈现为行车距离**；**目录与执行器必须同源**（目录里有而执行器没有 = 发给模型的假承诺）；RO 五键**全缺 → 工具不注册**。
- 实施细节见[B07-C33 批次文件](../docs/v1.0/06-实施执行/batches/B07-C33-模型侧只读查询工具.md)。

当前验证记录（2026-09-27，B07-C34 真实路网测距与 POI 检索领域契约，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2）：

- **本批为契约级**：新增 `RouteDistanceProvider` 与 `PoiSearchProvider` 两条**独立**协议及配套值对象。**本批新增测试文件**：`contract/test_travel_distance_poi_contracts.py`；`contract/test_travel_planning_contracts.py` 同步（2026-09-27 02:18）。
- **测试固化的硬契约**：**不扩大 `RouteProvider`**（它算的是累积链 origin→A→B→C，混用会**静默给出错误里程**）；**方向显式**（上游是"多起点→单终点"，要回答"一→多"必须对调参数，测出的是**回程**，路网距离**不对称**）；**序号归因硬契约**（上游只返回输入坐标的 1 基索引，故"同序等长"必须成立、测不出以 `unavailable` **占位绝不省略**——省略会让其后所有距离静默错位到另一个项目且**无可见症状**）；**`straight_line` 是测距口径不是交通方式**，两条守卫叠加（直线不得带时长 + `confirmed` 必须有距离与时长）使其**永远不可能是 `CONFIRMED`**——实测上游对直线返回的 `duration` 是 **`"0"` 而非缺席**；POI **检索面不带坐标/距离/行政区**故不能排序或测距、类别编码**原样保留不拆不译**、平台事实范围外字段（营业时间/评分/价格等）**一律不进契约**。
- **本批实测**：**当批门数字未留存**（跨会话区间）。相邻可比数字：区间前基线 **2851 passed, 1 skipped**、区间末 **2890 passed, 1 skipped**（C36）。
- **零消费者**：`DeterministicItineraryPlanner` 此时既不接受 `distance_provider` 也不接受 `poi_provider`。
- 实施细节见[B07-C34 批次文件](../docs/v1.0/06-实施执行/batches/B07-C34-真实路网测距与POI检索领域契约.md)。

当前验证记录（2026-09-27，B07-C35 高德 MCP 会话客户端与领域适配器，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2）：

- **本批为基础设施级**：`amap_mcp_client`（传输/会话/超时/取消穿透/错误归一，**不 import 任何领域契约**）+ `amap_mcp_adapter`（两条契约的厂商字段映射）。**本批新增测试文件**：`contract/test_amap_mcp_client.py`、`contract/test_amap_mcp_adapter.py`（2026-09-27 02:33 / 03:01）；`contract/test_travel_provider_adapters.py` 同步（03:10）。
- **测试固化的形态约束**：会话跨调用持有用 `AsyncExitStack`、`open`/`aclose` 幂等且 **`aclose` 不抛**（关闭在收尾路径上，再抛会盖掉调用方真正关心的错误）；**建会话失败即 fail-closed，不重试、不降级到 REST**；返回形态固定为单 text 块 + 裸 JSON，**四类形态偏差一律 fail-closed**（其中"解析结果不是对象"尤其重要——上层拿到的会是一个**看起来正常的空结构**）；带 key 的完整 URL **只存在于实例属性**，不进入日志/异常/错误详情（日志只记工具名与异常**类型名**）。
- **三条厂商实测形态（已固化为反例）**：测距口径只认 `maps_distance` 一个来源（与路径规划接口实测差约 0.7%）；直线口径 `duration="0"` 而非缺席（故对 `straight_line` **整体丢弃时长**）；查无此 ID 是"**成功 + 全空串**"（判据：顶层无有效 `id`）。批量起点上限 `MAX_ORIGINS_PER_CALL = 12` 只取**已实测通过**的值（**截断是静默的**，被丢掉的会变成"测不出"但它们其实可测）。
- **本批实测**：**当批门数字未留存**（跨会话区间）；本批测试**全部离线**（高德 adapter 为惰性构造）。相邻可比数字：区间前基线 **2851 passed, 1 skipped**、区间末 **2890 passed, 1 skipped**（C36）。
- 实施细节见[B07-C35 批次文件](../docs/v1.0/06-实施执行/batches/B07-C35-高德MCP会话客户端与适配器.md)。

当前验证记录（2026-09-27，B07-C37 报告自包含与非遗装饰、用餐落点接线，Conda `langchain_v1`）

- **本批为契约级**（改 `DeterministicItineraryPlanner` 构造面与「餐饮食宿不进候选」红线口径）+ 报告渲染层重做。
- **门 2890 passed, 1 skipped（改动前基线）→ 2912 passed, 1 skipped（终态，207.84s，净 +22）**。
- **新增用例 22 条**：`contract/test_report_renderer.py` **+9**（零外部引用红线、无图无灯箱、类别标识三条纪律、**按真实类别名的可达性**、回纹带、实用信息两条、返回顶部、交通方式前缀四种分支）；`contract/test_travel_planner_engine.py` **+10**（用餐落点九条 + 关键词一条）；`api/test_planning_reports_api.py` CSP 断言同步（1 条改写）。
- **两条自查出来的失效断言（都做了反证）**：
  1. `content.split("@media print")[1]` 命中的**不是**真正的打印块，而是样式表顶部的**中文注释**（"见 @media print"），`[1]` 因此拿到"从注释到文档结尾"。实测**把整个 `@media print { … }` 删光，原有三条打印断言仍全为 True**。已改锚到 `@media print {` 的花括号并以 `</style>` 收尾，改后删除打印块里的 `.to-top` 规则用例如期变红。
  2. 类别标识的守门用例原是 `_heritage_mark("传统" + keyword)` **遍历常量自身**构造输入，**常量对自己测自己恒真**，因而看不见"游艺条目排在元组末尾 ⇒ 对真实取值「传统体育、游艺与杂技」永不可达"这个真缺陷。已改用**十类非遗的实际类别名**逐条断言命中。
- **一条必挂用例（门照绿的原因值得记）**：`e2e/test_browser_planning_e2e.py::test_report_download_is_the_report_not_the_current_view` 仍在点已下线的 `.gallery img` 与等待 `#report-lightbox`，Playwright 必然 30s 超时抛错。它**只在 `tests/e2e` 下，而默认门只跑 `unit`/`component`/`api`/`contract`**——三轮门禁一次都没暴露它。已改用「勾选清单项」制造运行态并补 `.is-on` 断言。
- **一条依赖方向守卫**：`DeterministicItineraryPlanner` 引入 `asyncio` 顶层导入触发 `test_domain_imports_within_allowlist`（领域层白名单只有 12 个模块）。**未放宽白名单**，回退为逐日串行 `await`，代价已写进代码注释与批次文件。
- **测试全部离线**：新增用例不触网、不连 MySQL，POI 检索一律用可观测替身（`tests/contract/test_travel_planner_engine.py` 的 `_poi_provider`）。
- **真机实测**（不进测试，仅记录）：MCP 两能力**首次真实装配成功**；`measure_distances` 真实返回 `status=confirmed`（`kind=driving`、`dir=reverse`），证实 C34 的双守卫使直线口径永不可达 `confirmed` 属实；`search_around` 真实命中 10 条、`typecode` 多值符合契约。两日行程渲染出 **48228 字节单文件、外部引用 0 处、`<img>` 0 个**。
- **未验证**：真机问答链路（探针脚本被权限分类器拦截，未绕过）；浏览器实测（E2E 需 `HERITAGE_E2E_BROWSER=1`，本批**未跑**）；打印分页目视。
- 实施细节见[B07-C37 批次文件](../docs/v1.0/06-实施执行/batches/B07-C37-报告自包含与非遗装饰、用餐落点接线.md)。

当前验证记录（2026-09-27，B07-C36 MCP 能力的可选装配与配置键，Conda `langchain_v1` / Python 3.11.14 / pytest 9.0.2 / MySQL 8.0.31）：

- **本批为配置语义 + 装配边界，且是本区间唯一留存了前后门数字的一批**：新增 `AMAP_MCP_ENDPOINT`（必须 https）/ `AMAP_MCP_TRANSPORT`（缺省 `streamable_http`），凭据沿用既有 `AMAP_API_KEY` **不另设键**；两键留空 = 能力**不装配**（"未装配"是正常状态而非异常）；半配置/非 https/非法传输一律 fail-closed；**不复用旧键 `AMAP_MCP_URL`**；**按能力混合不按链路二选一**；**装配期不建立会话**（同步装配 vs 异步握手，故启动**不依赖外部服务可达**）；**不存在静默回退且这是结构性成立的**（REST 侧无对应实现，不是靠某条 `if` 挡住）。
- **本批新增测试文件**：`contract/test_travel_local_assembly.py`（**`local_assembly` 此前零测试覆盖，本批首补**）；`contract/test_travel_provider_adapters.py` 新增"高德 MCP 配置（纯增量能力，无二选一）"组。
- **本批测试全部离线**：三个 MySQL 事实源与高德 adapter 都是**惰性构造**（构造期零连接、零网络），`env` 显式注入故**不读任何 dotenv 文件**。
- **本批实测**：**改动前默认门 2851 passed, 1 skipped → 改动后 2890 passed, 1 skipped（净 +39，206.66s）**；MCP 相关目标文件 **207 passed**。
- **构造签名变更的影响面核实**：`LocalTravelProviderBundle.__init__` 新增 `distance`/`poi`（**仅关键字**）后，核实过**没有破坏任何调用点**：构造函数只有 `local_assembly.py` 一处调用，`dev_server.py` 只读 `.planner`。
- **遗留**：`distance`/`poi` 两个能力**仍零消费者**（`DeterministicItineraryPlanner` 不接受这两个 provider，模型侧也还没有消费它们的工具）。
- 实施细节见[B07-C36 批次文件](../docs/v1.0/06-实施执行/batches/B07-C36-MCP能力装配与配置.md)。




- `unit/component/api/contract` 各层目录均有一份最小 `conftest.py`，通过 `pytest_collection_modifyitems` 自动为所在层测试打 `unit` / `component` / `api` / `contract` / `evaluation` 标记；无需在单个测试文件手动加层标记。`integration/` 目录自 B07-C2 起同模式自动打 `integration` 标记。
- **默认快速回归门**：`python -m pytest Agent/tests/unit Agent/tests/component Agent/tests/api Agent/tests/contract -q -o log_cli=false`（自 B01 起 contract 纳入默认门，对应测试结构规范的目标门 `unit + component + api + contract`）；**不含 integration**。
- **MySQL 集成门**：`python -m pytest Agent/tests/integration -q -o log_cli=false`，显式运行；`AGENT_DB_*` 未配置时整体 skip，配置后仅访问授权库 `heritage_agent_v1`。
- 各层测试不得访问真实 Redis、真实 Chroma 持久库（`Agent/data/chromadb`）、真实 MinIO、真实外部网络或真实模型；测试应使用各层 fixture/mock 与临时目录隔离。integration 层例外：仅访问授权 MySQL 库 `heritage_agent_v1`（边界见上）。
- **evaluation 是显式门**：`python -m pytest -m evaluation -q`，不计入默认回归；运行前须单独完成副作用审查并记录。**已知副作用（C5.3 只读定位）**：运行 `evaluation/` 目录（或含它的全门）会经 `test_memory_evaluation.py::TestL3Stability` → `MemoryCoordinator()` → `get_vector_store()` 打开旧 `Agent/data/chromadb` 持久库并向 `acquire_write` 表追加行——canonical 门与零触碰口径必须排除它。

## 编写规则

2026-10-26恢复批次：`contract/test_tool_execution_journal.py`使用本机Python子进程和临时SQLite，真实kill仅针对测试自己创建的进程，模型/工具为零网络替身。覆盖部分提交、未知写入、权限撤销、费用、并发锁、scope和原时限；`fixtures/tool_recovery_worker.py`不是服务或产品入口。`integration/test_mysql_report_policy.py`增加正常/孤儿终结六格对拍；E2E检查点与回执强制独立文件。见[恢复记录](../docs/v1.0/06-实施执行/Harness工具轮恢复-实施记录.md)。

2026-10-26执行现场批次：`contract/test_run_context.py`、`test_visible_transcript.py`、`test_persistence_schema.py`及`integration/test_mysql_conversation_context.py`覆盖Run内摘要、真实SQLite提交/恢复、40/160/400条压力、技能总量、身份与输出持久化。显式收费协议探针：`python -m Agent.tests.evaluation.harness_run_context_live --execute`，须先配置r2隔离env与供应方窗口；前置是合成压力背景，摘要和后续工具/回答是真实模型，不计报告验收。结果见[批次记录](../docs/v1.0/06-实施执行/Harness执行现场压缩-实施记录.md)。

- 新测试按[测试结构规范](../docs/v1.0/05-正式规格/测试结构规范.md)选择目录和命名。
- 单元和组件测试默认使用 mock，不连接真实网络、数据库或模型。
- API 测试验证状态码、认证、响应结构和 SSE 事件，不在 router 测试中重复领域逻辑。
- 新增 v1.0 资源、事件或生命周期语义时，必须同步增加契约测试。
- 测试失败必须记录真实原因；不得通过删除断言、无理由 `skip` 或扩大 `xfail` 隐藏回归。
- 测试 fixture 数据必须脱敏、可重复、最小化。

## 迁移规则

现有测试仍在逐步迁移。未满足等价覆盖、收集可见、运行证据和迁移记录四项条件前，不得删除旧测试。详见[测试迁移计划](../docs/v1.0/06-实施执行/测试迁移计划.md)。

## 结果记录

每个 v1.0 Batch 应记录：执行环境、命令、收集数、通过/失败/跳过/xfail 数、外部依赖和未覆盖范围。未执行测试必须明确写明原因。

**B07-C18.1 前端验收隔离与体验收尾（2026-09-18）**：修复 profile 隐藏规划 tab 首次可见时长回答折叠未测量，以及候选交通说明缺少方式时出现前导冒号；浏览器 fixture 改为每轮随机高位测试用户，避免异常中断残留的历史 Thread 污染下次运行。定向前端契约 **27 passed**；`HERITAGE_E2E_BROWSER=1` 全量浏览器门连续两轮均 **2 passed**；默认门 **2269 passed, 1 skipped**；MySQL 集成门 **157 passed**。详见 [B07-C18.1 批次文件](../docs/v1.0/06-实施执行/batches/B07-C18.1-前端验收隔离与体验收尾修正.md)。

**B07-C19 前端交互重构与卡片问答化（2026-09-19）**：默认门 **2285 passed, 1 skipped**（较 C18.1 净 +16）、MySQL 门 **2442 passed, 1 skipped**、Django 门 **44 OK**、E2E **1 failed 1 passed**（主旅程 12/13，⑩ 为待裁定缺陷项显式报红；渲染安全 4/4）。新增契约 13 项，E2E 主旅程整文件重写（检查对象由面板 DOM 改为卡片入流 + 一次一张 + 草稿条条件渲染）。待裁定项 ⑩ 后由 C22 二期收口处置。详见 [B07-C19 批次文件](../docs/v1.0/06-实施执行/batches/B07-C19-前端交互重构与卡片问答化.md)。

**B07-C19.1 前端验收交互与视觉收尾修正（2026-09-19）**：纯前端，未新增 Python 用例。默认门 **2285 passed, 1 skipped**（零回归）；E2E 主旅程 12/13 + 渲染安全 4/4。同一处修复（对话列限宽 860px）同时治好"底部发送不美观"与"中间没交互感"两条。**未验证**：滚动条经典渲染路径（headless Edge 强制 overlay）。详见 [B07-C19.1 批次文件](../docs/v1.0/06-实施执行/batches/B07-C19.1-前端验收交互与视觉收尾修正.md)。

**B07-C20 行程内容补全与报告查看重塑（2026-09-19）**：契约级。默认门 **2297 passed, 1 skipped**、E2E 1 failed 1 passed（主旅程 12/13 + 渲染安全 4/4）。payload v4；报告安全契约的唯一例外（`img src` 放行站内 `/media/`）。**已知上游问题**：高德逐段路线间歇整段失败（行为正确、观感受影响）。详见 [B07-C20 批次文件](../docs/v1.0/06-实施执行/batches/B07-C20-行程内容补全与报告查看重塑.md)。

**B07-C21 地点消歧与 AI 叙述层（2026-09-19）**：契约级。默认门 **2381 passed, 1 skipped**、E2E 1 failed 1 passed；真实冒烟双流程 18/18。payload v5；同日第二轮修复裸市名省份缺陷（`infocode=30001` 归 FAILED）与叙述层解码延迟问题。详见 [B07-C21 批次文件](../docs/v1.0/06-实施执行/batches/B07-C21-地点消歧与AI叙述层.md)。

**B07-C23 执行层 LangGraph 归位与 durable interrupt 恢复（2026-09-20）**：默认门 **2399 passed, 1 skipped**、MySQL 集成 28 passed（原始记录未注明整门/定向）、E2E 12/13，真实冒烟"挂起→杀进程→新进程 resume" PASS。新增 `contract/test_langgraph_loop.py`。**部署要求**：必须配 `AGENT_CHECKPOINT_DB`；**"执行中 Run 的跨进程继续执行"仍未实现**。详见 [B07-C23 批次文件](../docs/v1.0/06-实施执行/batches/B07-C23-执行层LangGraph归位与durable-interrupt恢复.md)。

**B07-C22 规划交互 Agent 工具化（一期 / 二期 / 二期收口，2026-09-21）**：一期纯前端，默认门 2399（与 C23 持平）、契约门 1569、E2E 12/13；二期契约级（`ask_user` 拦截 + `update_draft` + `actor_user_id` 显式注入），默认门 **2424 passed, 1 skipped**、E2E **3 passed**；二期收口按用户裁定"加终态守卫 → 改实现"，默认门 **2424 passed, 1 skipped**（224.53s，零回归）、E2E **3 passed = 主旅程 13/13 首次全绿 + 渲染安全 4/4 + 交互旅程 4/4**。真机冒烟抓出 `mappingproxy` 不可 `json.dumps` 的真 bug。详见 [B07-C22 批次文件](../docs/v1.0/06-实施执行/batches/B07-C22-规划交互Agent工具化-设计方案.md) §9、§10。

**B07-C24 规划自发起与 `start_planning` 工具（2026-09-21）**：契约级。默认门 **2439 passed, 1 skipped**、E2E **3 passed**。**测试环境重大踩坑**：`conftest.py` autouse `mock_env` 注入的 `LLM_API_KEY=test-key` 经子进程继承顶替真实凭据 → 上游 401 → Run 秒级 failed，**外观与配置错误无法区分**。详见 [B07-C24 批次文件](../docs/v1.0/06-实施执行/batches/B07-C24-规划自发起与start_planning工具.md)。

**B07-C25 环境配置单文件化 + conftest 污染修正（2026-09-22）**：默认门 **2440 passed, 1 skipped**、MySQL **157 passed**、Django **44 OK**、E2E **3 passed**。删除 `conftest.py` 的 `LLM_API_KEY` 注入与 `${NAME}` 引用展开（**引用是 C24 实证的污染通道**）。两条须长期沿用的纪律：依赖"进程环境干净"的测试须对写入的**每个**键 `delenv` 自隔离；**涉密键断言只能断长度/指纹，不能断值**。详见 [B07-C25 批次文件](../docs/v1.0/06-实施执行/batches/B07-C25-环境配置单文件化.md)。

**B07-C26 多轮问答上下文与草稿写入（含 C27，2026-09-26）**：默认门 **2444 passed, 1 skipped**、MySQL **157 passed**、Django **44 OK**、E2E **3 passed**。依次暴露并修复 C26a（问答历史随 resume 丢失）、C26b（角色与顺序写反）、C27（**提示词自相矛盾**才是重复追问主因）。运行预算按**最坏情况**重定。**可复用教训**：诊断"模型为什么不照做"必须看它实际收到的消息；真实模型行为方差极大（九次采样交互轮数 0–4），单次判定无意义。详见 [B07-C26 批次文件](../docs/v1.0/06-实施执行/batches/B07-C26-多轮问答上下文与草稿写入.md)。

**B07-C28 交互答案的服务端落库（2026-09-26）**：API 契约级。默认门 **2503 passed, 1 skipped**（开工前基线 2468，净 **+35**，含 3 例同源守卫）、MySQL **157 passed**、Django **44 OK**、E2E **3 passed**。**真机实测暴露的洞**：首版只收纯数字 → 必填字段 `travel_days` 全部写不进草稿，比改前更糟；修复为剥**已声明的**单位 + 描述符要求纯数字。**未验证范围**：最后一版描述符改动未做真机验证（该次运行被权限拦截，如实登记不绕过）。详见 [B07-C28 批次文件](../docs/v1.0/06-实施执行/batches/B07-C28-交互答案的服务端落库.md)。

**B07-C29 报告视觉重做与交互放行（2026-09-26）**：**安全契约级**，推翻"报告预览零脚本执行"口径——iframe 由 `sandbox=""` 改为 `sandbox="allow-scripts"`（刻意不带 `allow-same-origin`），CSP 增 `script-src 'sha256-<hash>'`（哈希由固定脚本文本派生）、**不使用 `unsafe-inline`**；报告脚本另不得读写 storage、不得触碰 cookie。**当批门数字未留存**（跨会话区间）。详见 [B07-C29 批次文件](../docs/v1.0/06-实施执行/batches/B07-C29-报告视觉重做与交互放行.md)。

**B07-C30 报告面板可拖动与草稿快照卡片化（2026-09-26）**：处理用户验收反馈两条，面板三态结构与列表位置不变，草稿快照改卡片化。**当批门数字未留存**（跨会话区间）；本批未新增 Python 用例。**E2E 教训**：大面积失败先查端口占用与残留进程。详见 [B07-C30 批次文件](../docs/v1.0/06-实施执行/batches/B07-C30-报告面板可拖动与草稿快照卡片化.md)。

**B07-C31 候选明细归右栏（2026-09-26）**：用户主导的纯前端改版，触发理由是右栏只有数字摘要、用户在那里点确认等于**盲签**。新增 `buildCandidateBox()`（**零 `nodes.*` 读取**，把"画什么"与"画在哪"解耦）。**当批门数字未留存**（跨会话区间）。详见 [B07-C31 批次文件](../docs/v1.0/06-实施执行/batches/B07-C31-候选人明细归右栏.md)。

**B07-C32 撤除草稿条、草稿界面只在右栏快照（2026-09-26）**：撤干净而非藏起来——残留的候选容器**兼作守卫**，撤条后 `loadCandidate` 恒 `null`，候选数据根本不去拉；守卫改读 `state`。`DRAFT_PANEL_NAME` 改"规划快照"并同步注入模型的 UI 入口清单。**本批最值得记的测试方法论**：文案守卫原先断言在 HTML 文本上，撤条后那个名字已消失、守卫**仍全绿**（一句**注释**顶替了它）——**凡"契约要求两处字面量一致"的守卫，必须断言在真正生效的那一处**。**当批门数字未留存**（跨会话区间）。详见 [B07-C32 批次文件](../docs/v1.0/06-实施执行/batches/B07-C32-草稿界面迁右栏快照.md)。

**B07-C33 模型侧只读查询工具（2026-09-27）**：契约级。新增 `contract/test_heritage_query_source.py`、`contract/test_heritage_tools.py`。**三种"没有"必须分开说**（能力未装配 → 结构化错误 / 无匹配 → `count=0` 成功 / 有结果但缺坐标 → 成功 + 如实标注）；距离一律标 `distance_kind=straight_line_km`；**目录与执行器必须同源**；RO 五键全缺 → 工具不注册。**当批门数字未留存**（跨会话区间）。详见 [B07-C33 批次文件](../docs/v1.0/06-实施执行/batches/B07-C33-模型侧只读查询工具.md)。

**B07-C34 真实路网测距与 POI 检索领域契约（2026-09-27）**：契约级。新增 `contract/test_travel_distance_poi_contracts.py`。**不扩大 `RouteProvider`**（累积链，混用会静默给出错误里程）；**序号归因硬契约**（`unavailable` 占位**绝不省略**，省略会让其后距离静默错位且无可见症状）；**`straight_line` 是测距口径不是交通方式**，两条守卫叠加使其**永远不可能是 `CONFIRMED`**（实测上游对直线返回 `duration="0"` 而非缺席）；POI 检索面不带坐标/距离/行政区，平台事实范围外字段一律不进契约。**当批门数字未留存**（跨会话区间）。**零消费者**。详见 [B07-C34 批次文件](../docs/v1.0/06-实施执行/batches/B07-C34-真实路网测距与POI检索领域契约.md)。

**B07-C35 高德 MCP 会话客户端与领域适配器（2026-09-27）**：基础设施级。新增 `contract/test_amap_mcp_client.py`、`contract/test_amap_mcp_adapter.py`（全部离线，惰性构造）。`aclose` 幂等且**不抛**；**建会话失败即 fail-closed、不重试不降级到 REST**；返回形态四类偏差一律 fail-closed；**带 key 的 URL 只在实例属性**，日志只记工具名与异常**类型名**。三条厂商实测形态固化为反例（0.7% 差、直线 `duration="0"`、查无此 ID 为"成功 + 全空串"）。**当批门数字未留存**（跨会话区间）。详见 [B07-C35 批次文件](../docs/v1.0/06-实施执行/batches/B07-C35-高德MCP会话客户端与适配器.md)。

**B07-C36 MCP 能力的可选装配与配置键（2026-09-27）**：配置语义 + 装配边界，**本区间唯一留存前后门数字的一批**。新增 `contract/test_travel_local_assembly.py`（**`local_assembly` 此前零覆盖，本批首补**）。**门 2851 passed, 1 skipped → 2890 passed, 1 skipped（净 +39，206.66s）**；MCP 相关目标文件 **207 passed**。测试全部离线：三个 MySQL 事实源与高德 adapter 均为惰性构造，`env` 显式注入故不读任何 dotenv。**遗留**：`distance`/`poi` 两个能力**仍零消费者**。详见 [B07-C36 批次文件](../docs/v1.0/06-实施执行/batches/B07-C36-MCP能力装配与配置.md)。

**B07-C8 本地真实组合根验证（2026-09-07）**：`api/test_dev_server.py`、
`contract/test_canonical_composition.py`、`contract/test_model_provider.py` 定向门
**185 passed**。覆盖 published knowledge 三键 opt-in / 半配置拒绝、factory 显式透传、
异步 provider → BGE → MySQL 的资源释放顺序与同步误用 fail-closed。用户授权的
最小真实 DashScope Run 仅校验完成状态、knowledge evidence 注入和 append-only
Transcript；随机验证 Thread 后精确清理，未输出密钥、模型回答或资料正文。默认
canonical 回归门仅使用 `unit component api contract`，不收集 evaluation；旧
`Agent/data/chromadb` 前后内容指纹结果见
[B07-C8 批次文件](../docs/v1.0/06-实施执行/batches/B07-C8-本地canonical真实组合根验证.md)：
**1583 passed, 1 skipped**，前后均为 22 文件 / 15,632,462 B / 内容汇总
SHA-256 `51a3635d…`。

**B07-C9 本地 HTTP 认证与 SSE 验证（2026-09-07）**：Django `LiveServerTestCase`
以临时 SQLite 库创建真实 Session/CSRF，canonical FastAPI 经真实 HTTP 调 Django
verify endpoint；Thread → Run → SSE done → Transcript 全链路 **1 test OK**。不使用
认证 stub/MockTransport，不访问真实 MySQL、DashScope、旧 Chroma 或生产服务；见
[B07-C9 批次文件](../docs/v1.0/06-实施执行/batches/B07-C9-本地HTTP认证与SSE验证.md)。

**B07-C37 报告自包含与非遗装饰、用餐落点接线（2026-09-27）**：契约级 + 报告渲染层重做。`poi` 有了第一个消费者（午餐落点改由 `search_around` 检索所得，写进既有 `label`，**不升 payload 版本**）；报告**项目图集与灯箱整体下线**（`file://` 下必然失效，CSP 管不到下载件），代之以非遗装饰 + 实用信息段 + 返回顶部 + 打印封面改浅色 + 交通方式标签；CSP 的 `img-src 'self'` 移除并加**含 `data:` 的零外部引用守卫**。**门 2890 passed, 1 skipped → 2912 passed, 1 skipped（净 +22，207.84s）**。**对抗审核抓到 16 条、判真 7 条已修**，其中两条失效断言均做了反证；一条必挂 E2E 因默认门不跑 `tests/e2e` 而未暴露。**未验证**：真机问答（权限拦截）、浏览器实测、打印目视。详见 [B07-C37 批次文件](../docs/v1.0/06-实施执行/batches/B07-C37-报告自包含与非遗装饰、用餐落点接线.md)。



## B07-C40 单一模型配置

模型消费者统一使用 Agent/.env 的 LLM_*，不再读取独立 canonical 或摘要模型凭据。新增 test_shared_llm_configuration.py 15 项覆盖默认地址、旧前缀隔离、非法数值与请求参数消费；模型/config/dev_server 定向门 248 passed，MySQL integration 门 157 passed。最终默认门见 [C40 批次记录](../docs/v1.0/06-实施执行/batches/B07-C40-单一LLM模型配置.md)。不运行 evaluation，不调用真实付费模型。

## C44 收藏主线选择局部回归

`contract/test_route_focus.py` 覆盖受控模型阶段、授权收藏子集及取舍校验、手选保护、取消/超时、失败阻断和生成保存；全部使用离线替身。默认四目录门 3065 passed、1 skipped（启动时版本），随后最终六文件定向门 406 passed 覆盖增补。未运行真实模型或浏览器 E2E；完整范围与剩余空闲日阻断见 [C44 实施记录](../docs/v1.0/06-实施执行/B07-C44-第一阶段实施记录.md)。

## C68 测试树更新（2026-09-29）

旧 `Agent.agent` / 会话记忆 / context builder 的专属 component 与 evaluation 测试已随旧运行栈退役；本 README 中 C5 及更早对 `evaluation/test_memory_evaluation.py` 和旧 Chroma 写入副作用的描述是历史记录，不代表当前测试目录仍包含该 suite。当前新版回归及未通过项以 [B07-C68 记录](../docs/v1.0/06-实施执行/batches/B07-C68-旧对话与记忆运行栈整体退役.md) 为准。


## D-39 Thread 删除恢复与写入竞争（2026-10-27）

- `integration/test_mysql_thread_deletion_recovery.py`：完成事务内强杀回滚、owner 回执回滚、Run 行已删后的清单+标记恢复、多 Run 部分进度、未知计数跨进程、旧台账未知、清单不匹配、并发清理、响应丢失重放、墓碑丢失阻断。
- `integration/test_mysql_thread_deletion_writers.py`：报告发布/Plan 写入/Artifact 写入与撤销的顺序 A/B、入口检查通过后的 owner 栅栏、saved 幂等、发布与取消竞争、并发发布单版本、删除后不重开 open 操作/版本。
- `fixtures/thread_deletion_worker.py` 新增 `complete-crash`、`owner-crash`，以确定性崩溃点验证原子性。


## D-39 边界收口（2026-10-27）

- `integration/test_mysql_thread_deletion_legacy_upgrade.py`：pre-manifest 升级未知、attempts/显式空清单分类、已完成旧行不改写、升级事务前后强杀、重复 revoke。
- `integration/test_mysql_thread_deletion_capacity.py`：0/1/511/512/513 个 Run、513 跨批、批边界强杀、部分标记+缺失 Run 行、并发清理、分页守卫、标记缺失/范围外 Run 阻断。
- `fixtures/thread_deletion_worker.py` 新增 `batch-crash`、`upgrade-crash`、`upgrade-committed`。


## D-40 报告生成与终态（2026-10-27）

- `contract/test_report_settlement.py`：预算结算封闭映射、非终态 VALIDATION_ERROR、现场数值、精确/不足 1 token、缺 usage、真实 Policy 文案。
- `integration/test_mysql_report_policy.py`：真实 Policy/MySQL 结算，真实 ControlledLoop 两条预算分支。
- `api/test_stream_disconnect_authority.py`：真实 uvicorn chunked SSE 断流后 GET /runs 权威状态。
- `frontend/tests/unit/sse-stream.test.cjs`：共享 SSE 分类、原生/命名/不可解析终态、预算文案、草稿保护。
- `contract/test_working_draft.py`：路线绑定/公交模式/时间重叠/位置粒度/原子 update/固定用途/合成重放。

