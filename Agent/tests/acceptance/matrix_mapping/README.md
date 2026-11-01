# 248 矩阵逐条映射（8.0.1 中档）

> 2026-11-01。本目录是 `matrix_map.yaml` 的**人工映射层**：机器只统计“源表有没有写
> 测试起点”，这里补上“这条需求由哪个载体验收、判定是什么、现在什么状态”。

## 文件约定

`matrix_mapping/<GROUP>.yaml`，一组一个文件（并行编写，互不覆盖）：

```yaml
group: QUALITY
carrier_default: holdout        # 组级默认载体（可被单条覆盖）
entries:
  - id: QUALITY-02
    carrier: holdout            # holdout | contract | e2e | journey | live | review | architecture | manual
    target: Agent/tests/acceptance/search_holdout.yaml   # 载体文件（holdout/journey/e2e/contract/live 必填）
    assertion: top-5 命中 >=22/24，每子类 >=7/8
    current: missing            # covered（已有且跑过）| partial（有但不完整）| missing（没有）| manual（人工抽检）
    note: 现有 12 条最小集，需扩到 24 正例
```

## carrier 取值

| carrier | 含义 | target 要求 |
|---|---|---|
| `contract` | 单测/契约测试（pytest） | 测试文件路径，必须存在 |
| `e2e` | 浏览器端到端（Playwright） | 测试/脚本文件，必须存在 |
| `journey` | 真实用户旅程（run_scenario / live_browser） | 文件，必须存在 |
| `holdout` | 搜索 holdout（自然语言提问判分） | `search_holdout.yaml` |
| `live` | 真实模型/真实 provider 实测（不可离线复现） | 说明哪个场景名 |
| `review` | 模型评审（用户视角质量分） | `content_oracle.yaml` 或评审 rubric |
| `architecture` | 架构门禁（静态断言/装配锁） | 测试文件，必须存在 |
| `manual` | 只能人工抽检 | 说明抽检方式 |

## 判定纪律

- **不得**把“有测试文件”当成“这条需求被覆盖”：`assertion` 必须写这条需求自己的判定口径；
- `current=covered` 要求指出具体用例名或行号；
- 没有载体的写 `carrier: manual` + 原因，不硬凑；
- 全部 248 条必须出现，一条不漏（校验器会拒绝缺组/缺条）。
