# 需求与测试映射

从[需求编号表](../matrix_map.yaml)取得编号，再按前缀查找对应分组。例如 `QUALITY-01` 属于 `QUALITY.yaml`。每项记录描述验证方法和预期结果，执行结果需要单独核对。

```text
matrix_mapping/
├── API.yaml      # 接口行为
├── EDIT.yaml     # 编辑已有内容
├── REPORT.yaml   # 报告生成与交付
└── QUALITY.yaml  # 结果质量
```

## 字段说明

- `carrier` 指定验证方式。省略时使用组内的 `carrier_default`。常见方式有自动化测试、完整旅程、固定题集、真实模型和人工评审。
- `target` 指向测试文件或场景。选择 `contract`、`e2e`、`journey`、`architecture` 时需要可定位的文件。
- `assertion` 写明用户能观察到的结果或可量化的判定条件。
- `current` 可填 `covered`、`partial`、`missing`、`manual`，分别表示已有覆盖、部分覆盖、缺失、需要人工检查。标记为 `covered` 时应在 `evidence` 中指出用例、位置或命令。

从仓库根目录执行以下命令，核对需求的编号、分组、状态和证据引用。该命令不执行每条需求对应的测试。

```bash
python -m Agent.tests.acceptance.matrix_mapping_check
```
