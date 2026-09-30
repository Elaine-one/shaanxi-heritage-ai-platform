# -*- coding: utf-8 -*-
"""图谱同步状态（源指纹元节点）的读写。

旧栈把同步状态放在本地文件 ``sync_status.json``（``data_hash`` +
``last_sync``）；本实现把同一语义写进图谱自身的元节点
``(:GraphSyncMeta {key: 'heritage_facts'})``，随图谱一起被复制/重建，
不再依赖工作目录里的散落文件。

只读写这一个元节点；不触碰任何事实节点或关系。
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["META_LABEL", "META_KEY", "GraphSyncState", "SyncStateRecord"]

META_LABEL = "GraphSyncMeta"
META_KEY = "heritage_facts"


@dataclass(frozen=True)
class SyncStateRecord:
    """已落账的同步状态（``data_hash`` 为 None 表示未同步过）。"""

    data_hash: str | None
    row_count: int | None
    synced_at: str | None


class GraphSyncState:
    """``(:GraphSyncMeta)`` 元节点的读/写（driver 显式注入，无全局状态）。"""

    def __init__(self, driver) -> None:
        if driver is None:
            raise ValueError("Neo4j driver is required")
        self._driver = driver

    def read(self) -> SyncStateRecord:
        """读取已落账指纹；节点不存在或属性缺失一律返回空记录（不抛错）。"""
        with self._driver.session() as session:
            record = session.run(
                f"MATCH (m:{META_LABEL} {{key: $key}}) "
                "RETURN m.data_hash AS data_hash, m.row_count AS row_count, "
                "toString(m.synced_at) AS synced_at",
                key=META_KEY,
            ).single()
        if record is None:
            return SyncStateRecord(None, None, None)
        row_count = record["row_count"]
        return SyncStateRecord(
            data_hash=record["data_hash"],
            row_count=int(row_count) if row_count is not None else None,
            synced_at=record["synced_at"],
        )

    def write(self, *, data_hash: str, row_count: int) -> None:
        """写入/刷新指纹（幂等 upsert；失败向上抛，由调用方决定是否继续）。"""
        if not isinstance(data_hash, str) or not data_hash:
            raise ValueError("data_hash 不得为空")
        with self._driver.session() as session:
            session.run(
                f"MERGE (m:{META_LABEL} {{key: $key}}) "
                "SET m.data_hash = $data_hash, m.row_count = $row_count, "
                "m.synced_at = datetime()",
                key=META_KEY, data_hash=data_hash, row_count=int(row_count),
            ).consume()
