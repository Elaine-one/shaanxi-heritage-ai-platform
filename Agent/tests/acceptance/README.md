# T5 验收基线（8.0）与上线检查单（8.3）

> 状态：**8.0.1 已自动生成；8.0.2–8.0.4 为待用户评审冻结的草案**。
> 方案 §8.0 明确：冻结评审 = 用户确认；248 YAML 正文编写工期按缺口规模另估。

## 生成物

| 文件 | 性质 | 重新生成 |
|---|---|---|
| `matrix_map.yaml` | 8.0.1 自动生成（勿手改） | `python -m Agent.tests.acceptance.build_matrix_map` |
| `MATRIX_GAPS.md` | 8.0.1 自动生成（勿手改） | 同上 |
| `search_holdout.md` | 8.0.2 草案（待冻结） | 人工评审 |
| `content_oracle.md` | 8.0.3 草案（待冻结） | 人工评审 |
| `d44_scope.md` | 8.0.4 范围引用（待冻结） | 人工评审 |

一致性校验（CI 用）：

```bash
python -m Agent.tests.acceptance.build_matrix_map --check
```

## 8.0.1 现状（本机实跑，2026-11-01 口径修正）

| 指标 | 数值 |
|---|---|
| 规格章节条目（§1–§10，21 组） | **248** |
| 已有测试起点（covered） | 17 |
| 测试文件缺失（gap） | 12 |
| 源表无测试起点列（needs_review） | **219** |
| 显式无对应场景（no_scenario） | 0 |

**口径修正**：旧版生成器只认 17 个前缀，漏掉 UI(20)/FLOW(12)/LIVE(10)/REG(7) 共 49 条，
又把 §11 之后历史执行记录里复用的 `STAGE-01..04` 当成规格条目（其中 4 条含测试文件，
被误算成 covered），因此旧数为 203/21/8/174。现口径：

- 只统计源文档**规格章节 §1–§10** 的 21 个分组，逐组相加恰为 248（与方案一致）；
- 历史区（§11 之后）编号属执行记录，不计入；重复编号涨为硬错误（fail-closed）；
- 复核基准写死在 `Agent/tests/contract/test_matrix_map_entries.py`，口径再跑偏会直接红。

**映射层**：`matrix_mapping/*.yaml` 是逐条人工映射（248 条全覆盖才通过），
校验命令 `python -m Agent.tests.acceptance.matrix_mapping_check`。

## 冻结流程

1. 用户抽检 `MATRIX_GAPS.md` 中每批 ≥10 条（方案 §8.0.1）；
2. 对 `needs_review` 人工补 `test_files`（在本目录维护 `matrix_overrides.yaml`，
   与自动生成物分离），或显式登记"无对应场景"；
3. 冻结后本目录文件视为基线，改动需评审并重跑 `--check`。

## 8.3 上线检查单（可执行）

| # | 项 | 命令/证据 | 通过标准 |
|---|---|---|---|
| 1 | 默认门 | `python -m pytest Agent/tests/unit Agent/tests/component Agent/tests/api Agent/tests/contract -q` | 全绿（当前基线 3862 passed / 2 skipped，2026-11-01 实测） |
| 2 | MySQL 集成门 | `AGENT_DB_ENV_FILE=<绝对路径>/data/test-mysql-t1/test.env python -m pytest Agent/tests/integration -q` | 全绿（基线 370/8） |
| 3 | 前端单元 | `node --test frontend/tests/unit/*.test.cjs` | 全绿（基线 58） |
| 4 | 前端语法 | `node --check frontend/js/pages/agent-workbench.js` 等 | 无输出 |
| 5 | 矩阵映射同步 | `python -m Agent.tests.acceptance.build_matrix_map --check` | `matrix map 同步 OK` |
| 5b | 矩阵逐条映射 | `python -m Agent.tests.acceptance.matrix_mapping_check` | 248 条全覆盖、0 问题 |
| 5c | 报告模型评审 | `python -m Agent.tests.acceptance.run_scenario review --limit 3` | 五项打分 + P0/P1 清单 |
| 5d | 6 画像体验 | `python -m Agent.tests.acceptance.user_personas` | 逐画像对话与截图进 `temp/live-browser/` |
| 6 | 隔离审计 | 见下方 SQL | 计数为 0（无遗留测试数据） |
| 7 | 配置清单 | 附录 B 全部键已在 `.env.example` | 逐项核对 |
| 8 | 回退预案 | §0.8 基线固化结果 | 可执行 |
| 9 | 真实用户旅程（可选，非 CI） | `python -m Agent.tests.acceptance.live_browser_journey [--with-report]` | 知识问答不误判出行；出行意图弹批量卡；逐题作答；刷新/断网恢复；新建对话隔离 |

隔离审计（在**测试库**执行，不连业务库）：

```sql
SELECT 'threads' AS t, COUNT(*) FROM threads WHERE user_id LIKE 'ituser-%'
UNION ALL SELECT 'runs', COUNT(*) FROM runs WHERE user_id LIKE 'ituser-%'
UNION ALL SELECT 'ops', COUNT(*) FROM report_operations WHERE owner_user_id LIKE 'ituser-%'
UNION ALL SELECT 'artifacts', COUNT(*) FROM artifacts WHERE artifact_id IN (
    SELECT artifact_id FROM artifacts a JOIN report_operations o
      ON a.operation_id = o.operation_id WHERE o.owner_user_id LIKE 'ituser-%')
UNION ALL SELECT 'usage', COUNT(*) FROM runtime_events WHERE payload_json LIKE '%ituser-%'
UNION ALL SELECT 'counters', COUNT(*) FROM thread_execution_counters c
      WHERE NOT EXISTS (SELECT 1 FROM threads t WHERE t.thread_id = c.thread_id);
```

`counters` 一行应为 0（无孤儿计数行）。

## 未完成项（需真实 provider / 用户环境）

| 项 | 原因 | 交付 |
|---|---|---|
| 8.2.a–g 真实验收 | 本机无生产 provider 凭据；需按 §8.2 顺序在用户环境执行 | `MATRIX_GAPS.md` + 回放夹具（8.1）+ 本检查单 |
| 248 YAML 正文 | 方案 §8.0.1 明确"映射完成后按缺口规模另估" | 映射已完成，待用户确认后开工 |
| 8.0.2/8.0.3/8.0.4 冻结 | 需用户评审确认 | 本目录同名草案 |
