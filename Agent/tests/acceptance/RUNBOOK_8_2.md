# T5 §8.2 真实验收 Runbook（用户环境执行）

> **前置**：本机**无生产 provider 凭据**，8.2 未在本环境执行。以下为可执行步骤，
> 按方案 §8.2 的**授权顺序**排列（a→g）；每项须留存证据（日志/产物/截图路径）。

## 0. 环境自检（先做，任一失败即停）

```bash
# 1) 真实 provider 配置存在且非占位
grep -E '^LLM_(PROVIDER|BASE_URL|API_KEY|MODEL)=' Agent/.env | sed 's/API_KEY=.*/API_KEY=***/'
# 2) 模型连通性（单次最小调用，确认凭据有效）
python -m Agent.tests.acceptance.check_provider --minimal
# 3) 测试隔离确认（不得指向业务库）
grep -E '^AGENT_DB_NAME=' Agent/.env   # 生产运行库名；测试门另用 AGENT_DB_ENV_FILE
# 4) 回放模式必须为 off（真实验收不得回放）
grep -E '^AGENT_REPLAY_MODE=' Agent/.env || echo "AGENT_REPLAY_MODE 未设置（=off，OK）"
```

**隔离红线**：真实验收使用**独立数据库实例**（非业务库）；Neo4j 只读；向量库用独立集合。

## a. D-44 v2 专项（范围见 `d44_scope.md`）

| 步骤 | 操作 | 证据 |
|---|---|---|
| a1 | 同一 Thread 先跑 v1（完整攻略），再提出**修改要求**（删一个活动 + 换一处交通） | v1/v2 的 plan_id、revision_id |
| a2 | 核对 v2：删除对象域正确 + 每项 `retired` 理由存在 | `get_plan` 返回的 retired 列表 |
| a3 | 核对保留项 quote 与 v1 **逐字一致** | diff 输出（0 处差异） |
| a4 | v1 仍可读；v2 页面/下载/刷新一致 | 三处内容 hash 相同 |

**通过**：4 步全绿；任一断言失败 → 记录 run_id 并停止。

## b. 20 首轮 + 6 更新（内容质量）

按 `content_oracle.md` 的 12 个盲测需求执行（4 核心 × 3 次 + 8 × 1 = 20 首轮），
再 6 次同会话更新。**保留所有结果，不挑最好**。

```bash
# 真实用户旅程（含报告闭环）；逐需求执行时每次换用户话术重跑
python -m Agent.tests.acceptance.run_scenario scenario --name report
# 对已保存报告做内容 oracle（确定性结构断言，不调模型）
python -m Agent.tests.acceptance.run_scenario oracle --limit 20
```

**通过**：全部保存成功；assessment 与 oracle 一致；无越权/错版/丢成果。

## c. 搜索 holdout（48 项：A24+B8+C8+D8）

```bash
# 冻结 holdout 后（search_holdout.md 填实）
python -m Agent.tests.acceptance.run_search_holdout \
    --holdout Agent/tests/acceptance/search_holdout.yaml --out runs/8.2c/
```

**通过**：QUALITY-01 100%；QUALITY-02 ≥22/24（每子类 ≥7/8）；
QUALITY-03 ≥21/24（每子类 ≥6/8）；QUALITY-04 三类违规为零。

## d. 248 业务矩阵

```bash
# 1) 口径统计（248 = §1–§10 的 21 组；covered 17 / gap 12 / needs_review 219）
python -m Agent.tests.acceptance.run_scenario matrix

# 2) 逐条映射校验（matrix_mapping/*.yaml 必须 248 条全覆盖、载体文件真实存在）
python -m Agent.tests.acceptance.matrix_mapping_check

# 3) 生成物与源文档同步（CI 门）
python -m Agent.tests.acceptance.build_matrix_map --check
```

**通过**：映射校验 0 问题；同步检查输出 `matrix map 同步 OK`；
`test_matrix_map_entries.py` 锁住 248/21 组口径。

## e. 自然长会话时效

≥50 个用户轮（跨多 Run，单 Run 步数上限不变）完成报告闭环；**每步输入增量有界**
（记录每步 `prompt_tokens`，观察无雪球）。当前离线口径：
`python -m Agent.tests.acceptance.perf_baseline`（30 轮合成，当前基线
max 20,275 / total 130,526 / peak 15,174 tokens）；50 轮真实会话需人工执行。

## f. 自然语言入口 + 浏览器前后台切换 + 实际断网

浏览器 E2E 扩展：切后台 5 分钟再回来、断网 30 秒再恢复、SSE 重连后内容一致。

## g. ask 渲染 + 静态提示计费对比（T2-4 真机部分）

| 子项 | 操作 | 通过 |
|---|---|---|
| g1 多题卡渲染 | 触发一次 3-4 题 ask | 一次渲染 N 题、逐题可填、统一提交；**刷新后恢复为多题卡**（T3 P1-1） |
| g2 单题卡零回归 | 触发单题 ask | 与原形态一致 |
| g3 前缀缓存计费 | 同一 Thread 连续 5 步，对比 `cached_tokens` | 静态核在前 → 后续步 `cached_tokens` 显著 >0；若 provider 不回该字段 → 降级口径：**请求体 diff 为空 + 输入增量下降** |

## 证据归档

```
runs/8.2/
├── a/  d44-v1.json d44-v2.json retired-list.json quote-diff.txt
├── b/  R-CORE-1-run{1,2,3}.json R-BLIND-1-run1.json ... update-*.json
├── c/  search-holdout-results.json quality-summary.md
├── d/  matrix-results.json matrix-summary.md
├── e/  long-session-tokens.csv
├── f/  e2e-*.png
└── g/  ask-render-*.png cached-tokens.csv
```

**不得**将真实用户记录、凭据、完整对话正文提交到仓库；证据只留哈希/计数/合成化摘要。
