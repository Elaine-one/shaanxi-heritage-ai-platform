# -*- coding: utf-8 -*-
"""NEAR 邻近距离图谱侧的读与**单边**删除（仅供显式运维命令使用）。

与 :mod:`near_relations`（纯函数：算期望值）配对：这里只负责"图谱里现在
有什么"，以及按**精确端点对**删除一条边。没有"清空全部 NEAR"的能力——
旧栈那种 ``MATCH (:Heritage)-[r:NEAR]->(:Heritage) DELETE r`` 的破坏性写法
刻意不提供。
"""

from __future__ import annotations

__all__ = ["read_near_relations", "read_imported_near_relations", "delete_near_relation"]


def read_near_relations(driver) -> dict[tuple[int, int], float | None]:
    """读出全部 ``(:Heritage)-[:NEAR]->(:Heritage)`` 边，键为 ``(from_id, to_id)``。"""
    with driver.session() as session:
        records = session.run(
            "MATCH (a:Heritage)-[r:NEAR]->(b:Heritage) "
            "RETURN a.id AS from_id, b.id AS to_id, r.distance_km AS distance_km"
        )
        return {
            (int(record["from_id"]), int(record["to_id"])): record["distance_km"]
            for record in records
        }


def read_imported_near_relations(driver) -> dict[tuple[int, int], float | None]:
    """只读**导入管理**的 NEAR 边（``managed_by`` 为 heritage_import 或缺省）。

    人工创建的 NEAR 边（``managed_by='manual'`` 等）不出现在结果里，因此
    基于该视图的对账永远不会把它们当作失效边删除。
    """
    with driver.session() as session:
        records = session.run(
            "MATCH (a:Heritage)-[r:NEAR]->(b:Heritage) "
            "WHERE coalesce(r.managed_by, 'heritage_import') = 'heritage_import' "
            "RETURN a.id AS from_id, b.id AS to_id, r.distance_km AS distance_km"
        )
        return {
            (int(record["from_id"]), int(record["to_id"])): record["distance_km"]
            for record in records
        }


def delete_near_relation(driver, from_id: int, to_id: int) -> bool:
    """按精确端点对删除一条 NEAR 边；不存在时返回 ``False``（不算失败）。"""
    with driver.session() as session:
        result = session.run(
            "MATCH (a:Heritage {id: $from_id})-[r:NEAR]->(b:Heritage {id: $to_id}) "
            "WHERE coalesce(r.managed_by, 'heritage_import') = 'heritage_import' "
            "DELETE r RETURN count(*) AS deleted",
            from_id=int(from_id), to_id=int(to_id),
        ).single()
    return bool(result and result["deleted"])
