# -*- coding: utf-8 -*-
"""运维脚本包：显式执行的维护/同步命令，不参与服务启动与请求链路。

| 模块 | 用途 |
|---|---|
| ``sync_heritage_graph`` | 从 heritage_db 同步派生图谱（源指纹一致即跳过；``--force`` 重放） |
| ``prune_graph_legacy_user_nodes`` | 删除旧系统遗留在图谱里的用户侧节点（User / Preference） |
| ``prune_graph_stale_near_relations`` | 删除已不成立的 NEAR 邻近关系 |
| ``sync_heritage_corpus`` | 知识语料索引的查看 / 同步 / 重建 / 下架 |
| ``ops_log`` | 上述命令共用的运行留痕（``Agent/logs/ops/*.jsonl``） |
| ``audit_runtime_lifecycle`` | 只读审计 Run/Checkpoint/报告生命周期异常；显式 ``--compact-checkpoint --apply`` 压实 checkpoint.db |
| ``download_model`` | 下载本地嵌入模型 |

约定：所有命令**默认只读预览**，写入必须显式 ``--apply``；命令不读取除
既有配置键以外的环境变量，也不在 import 期产生任何副作用。
"""
