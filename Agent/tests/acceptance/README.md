# Agent 验收资料

本目录包含离线验收工具、固定题集和历史测试矩阵。日常测试命令与分层见 [Agent 测试指南](../README.md)，自动化任务以 [CI 配置](../../../.github/workflows/ci.yml)为准。

## 内容与使用

- `run_scenario.py`、`report_review.py` 和 YAML 题集支持针对规划、报告和知识检索的专项检查；涉及真实供应方的场景需要单独配置，并可能产生费用。
- `matrix_mapping/` 和 `matrix_map.yaml` 是历史需求与测试的映射，可用于追查既有覆盖；文件或测试存在不等于用户体验已验收。
- `build_matrix_map.py` 依赖不随公开仓库提供的历史测试矩阵。只有本机具备对应资料时才能重新生成，不能作为全新检出的默认 CI 检查。生成物口径由随仓库跟踪的摘要夹具 `../contract/matrix_map_digest.json` 锁定（仅元数据与 sha256）：本机有源文档时，先运行 `python -m Agent.tests.acceptance.build_matrix_map` 同步生成物，再运行 `python -m Agent.tests.acceptance.matrix_digest` 刷新摘要。
- 本目录其余阶段清单和评审记录是历史材料，记录当时的范围与结果，不代表当前版本的发布状态或待办任务。

运行验收时先确认隔离数据、服务配置和适用范围。真实模型、外部服务及浏览器旅程与离线测试分别记录结果。
