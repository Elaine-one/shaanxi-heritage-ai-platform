# -*- coding: utf-8 -*-
"""运维脚本包：显式执行的维护/同步命令，不参与服务启动与请求链路。

| 模块 | 用途 |
|---|---|
| ``sync_heritage_graph`` | 从 heritage_db 同步派生图谱（源指纹一致即跳过；``--force`` 重放） |
| ``prune_graph_legacy_user_nodes`` | 删除旧系统遗留在图谱里的用户侧节点（User / Preference） |
| ``prune_graph_stale_near_relations`` | 删除已不成立的 NEAR 邻近关系 |
| ``sync_heritage_corpus`` | 知识语料索引的查看 / 同步 / 重建 / 下架 |
| ``audit_runtime_lifecycle`` | 只读审计 Run/Checkpoint/报告生命周期异常；显式 ``--compact-checkpoint --apply`` 压实 checkpoint.db |
| ``base_data_pack`` | 基础数据包的查看/校验/构建/导入等维护子命令 |
| ``index_provenance`` | 只读输出已发布索引的溯源 JSON |
| ``download_model`` | 下载本地嵌入模型 |

运行留痕共用模块已归位到 ``Agent/observability/ops_log.py``（``Agent/logs/ops/*.jsonl``）。

运行留痕共用模块已归位到 ``Agent/observability/ops_log.py``（``Agent/logs/ops/*.jsonl``）。

约定：同步/清理/导入类命令默认只读预览，写入须显式 ``--apply``；
``download_model`` 与 ``index_provenance`` 为显式输出工具。命令不读取除
既有配置键以外的环境变量，也不在 import 期产生任何副作用。
"""
