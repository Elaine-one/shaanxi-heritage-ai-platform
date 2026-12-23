# 上线验收检查单（2026-11-01 历史记录）

> 以下命令与通过数为 2026-11-01 的实测记录，当前结果以 CI 为准。所有命令在**仓库根**执行，需要三个服务已启动
> （Django 8000 / Agent 8010 / nginx 80）。真实模型走 `Agent/.env` 的 `LLM_*`。

## 一、你可以直接点的（浏览器，真实用户操作）

打开 <http://127.0.0.1/pages/agent-workbench.html>，登录后点「新建对话」，依次说：

1. **问知识**（不应弹规划卡，应直接回答）：
   > 秦腔是什么？有哪些代表剧目？
2. **表达出行意图**（应弹**批量提问卡**，一次 2–4 题）：
   > 我想去陕西玩几天，看看非遗，有什么建议吗？
   - 在卡上逐题点选项/填字 → 统一提交；**不要**在正文里打字代替。
3. **补充条件**：
   > 我从西安出发，大概三四天，开车方便一些。
4. **表达偏好**：
   > 比较喜欢传统手艺，不太想赶行程，轻松一点。
5. **刷新页面**：历史仍在、输入框可用。
6. **再推进**：
   > 那帮我安排一下吧。
7. **生成攻略**：右侧报告卡点「**生成攻略**」。
   - 期望：卡片最终出现「**查看攻略 / 下载**」（保存成功）；若工作稿条件不足，会显示阻塞原因而不是空按钮。
8. **新建对话**：右侧历史出现第二个会话，正文为空；在新会话里再问一句出行意图，应同样弹卡。

**预期现象**：报告结果可能是「部分安排待落实」（partial）——这是如实标注，不是失败；
报告正文不应出现「资料依据」这类内部证据区，底部只有一句 AI 声明；
证据仍在后台数据库里（可追溯），用户看不到。

## 二、命令行验收（我跑或你跑都一样）

| 验收项 | 命令 | 期望 |
|---|---|---|
| 默认门禁 | `python -m pytest Agent/tests/unit Agent/tests/component Agent/tests/api Agent/tests/contract -q` | 3765 passed / 2 skipped |
| MySQL 集成 | `AGENT_DB_ENV_FILE=<隔离实例目录>/test.env python -m pytest Agent/tests/integration -q`（实例由 `scripts/harness_test_mysql.py` 创建） | 370 passed / 8 skipped |
| 用户旅程（含报告） | `python -m Agent.tests.acceptance.run_scenario scenario --name report` | 12/12 |
| 6 画像体验 | `python -m Agent.tests.acceptance.user_personas` | 6 个画像逐轮记录；首轮即弹 4 题卡、报告可保存 |
| 用户旅程（含切后台/长会话） | `python -m Agent.tests.acceptance.run_scenario scenario --name report_extended` | 14/14 |
| 搜索 holdout | `python -m Agent.tests.acceptance.run_scenario holdout [--group X]` | **48 条**（A24+B8+C8+D8，保留集 36）；2026-11-01 实测 A 23/24、B 8/8（判分修复后离线验算）、C 8/8、D 7/7（1 条额度中断排除） |
| 内容 oracle（脚本硬门） | `python -m Agent.tests.acceptance.run_scenario oracle --limit 20` | 全部 PASS（C-01..C-07：结构/内部术语/钟点/待落实段/不出现内部证据区） |
| 报告质量评审（模型） | `python -m Agent.tests.acceptance.run_scenario review --limit 3` | 用户视角五项打分 + P0/P1 问题清单；不阻断，但 P0/P1 进交付清单 |
| 248 矩阵统计 | `python -m Agent.tests.acceptance.run_scenario matrix` | **248 条 = covered 17 / gap 12 / needs_review 219**（§1–§10 的 21 组，历史区不计入） |
| 矩阵逐条映射 | `python -m Agent.tests.acceptance.matrix_mapping_check` | 248 条全覆盖、载体文件存在、0 问题 |
| 性能基线 | `python -m Agent.tests.acceptance.perf_baseline` | max 20,275 / total 130,526 / peak 15,174 |
| 6 画像体验测试 | `python -m Agent.tests.acceptance.user_personas` | 各画像逐轮对话/截图；产出体验问题清单（不判分） |
| 回放离线（可选） | 用 `AGENT_REPLAY_MODE=replay AGENT_REPLAY_PATH=Agent/tests/fixtures/replay/smoke.jsonl` 启动后跑 `scenario --name quick` | 3/3，且 provider 可指向死端口 |

## 三、冻结评审结论（2026-11-01 已拍板）

1. **248 矩阵**：接受"人工映射另估"，按**中档**执行——能自动化的接进门禁，接不上的
   归 holdout / 报告评审 / 真实浏览器旅程三类载体，确实测不了的如实标 `manual`。
2. **搜索 holdout**：扩到 **48**（A 24 正例 + B 8 诱饵 + C 8 过期 + D 8 资料不足，
   16 条保留集由子智能体出题、我不参与调试）。
3. **内容 oracle**：脚本 6 条保留作硬门，另加**模型评审**（用户视角打分）。
4. **根目录 8 个 `_*.py`**：已删除。

## 四、本次实测产物（可直接打开）

| 内容 | 路径 |
|---|---|
| 报告成品（HTML，浏览器直接打开） | `temp/report-latest.html` |
| 报告成品（纯文本，便于快速读） | `temp/report-latest.txt` |
| 搜索 holdout 逐题明细 | `temp/live-browser/holdout-report.json` |
| 内容 oracle 判定明细 | `temp/live-browser/oracle-report.json` |
| 浏览器旅程截图/接口流水 | `temp/live-browser/`（`*.png`、`api-log.json`） |

页面内查看报告：打开 <http://127.0.0.1/pages/agent-workbench.html>，在对应会话右侧
报告卡点「查看攻略」；「下载」拿到同一份 HTML。

## 五、已知限制（不隐瞒）

- 报告 `assessment` 多为 `partial`（天气/预约这类时效信息如实标注待核实）；
- 极模糊的问题可能触发单轮预算耗尽提示，按提示回「继续」即可（holdout runner 已按真实用户行为处理）；
- **holdout H-06 是已知失分**：问"西安管身很长的吹奏乐器"，模型把特征联想到"笙/管子/笛"
  并答成西安鼓乐，没有查"箫"——而库里确有 `高陵洞箫`（id=6，西安市，传统音乐），
  `query_heritage(name="箫")` 可直接命中。根因是模型联想偏差，不是检索工具缺陷；
  按冻结纪律保留难例、不放宽阈值（正例阈值 75%，实测 90%）。
- 8.2 的 248 场景全矩阵执行仍依赖"人工映射 + 冻结夹具"，当前只有 smoke 一份真实回放夹具。
