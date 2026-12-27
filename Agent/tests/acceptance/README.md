# 场景验收

场景验收关心一次完整操作的结果。例如用户要求调整某天的活动，除了检查任务是否完成，还要比较修改前后的其他日期、出行约束和最终攻略。

```text
Agent/tests/acceptance/
├── run_scenario.py         # 规划场景
├── live_browser_journey.py # 页面交互
├── report_review.py        # 攻略评审
├── content_oracle.yaml     # 内容标准
├── search_holdout.yaml     # 检索题集
├── matrix_map.yaml         # 需求编号
├── matrix_mapping/         # 验证依据
└── matrix_mapping_check.py # 映射检查
```

## 选择验证方式

- **查覆盖范围**　通过[需求映射](matrix_mapping/README.md)定位用例和判断依据。历史记录只说明对应版本的检查结果。
- **复现用户操作**　在隔离环境执行场景，记录用户输入、工作稿版本和实际交付文件。连接真实模型或外部服务前核对目标与费用。
- **判断交付质量**　对照内容标准逐项检查攻略，区分行程缺失、证据不足和页面显示问题。

## 更新需求映射

原始需求表不随仓库提供。持有原表并确认需要更新时，先运行 `python -m Agent.tests.acceptance.build_matrix_map`，检查生成的映射和缺口清单，再运行 `python -m Agent.tests.acceptance.matrix_digest` 更新[摘要](../contract/matrix_map_digest.json)。不要为消除校验失败直接修改摘要。
