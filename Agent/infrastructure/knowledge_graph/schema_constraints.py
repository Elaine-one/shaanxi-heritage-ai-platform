# -*- coding: utf-8 -*-
"""幂等图谱约束/索引 DDL 与校验（Neo4j 5 ``IF NOT EXISTS``）。

约束与索引只加不删：名称固定，``CREATE ... IF NOT EXISTS`` 重复执行是
空操作，因此 ``ensure_schema`` 天然幂等且失败安全（单条失败不阻断其余）。

身份模型与现有写入器一致：

- ``Heritage.id`` 唯一（稳定身份）；
- ``Category/Region/Level/Batch/Dynasty.name`` 唯一（按 name 合并的身份模型）；
- ``Inheritor.name``、``Location.name`` 只建**普通索引**——同名可能是不同
  人/不同点位，不得用唯一约束强行合并。
"""

from __future__ import annotations

__all__ = ["SCHEMA_OBJECTS", "statement_for", "ensure_schema", "preview_schema"]

_KIND_TOKEN = {"constraint": "CONSTRAINT", "index": "INDEX"}

#: 计划内的约束/索引清单（名称固定，供 SHOW CONSTRAINTS / SHOW INDEXES 对账）。
SCHEMA_OBJECTS = (
    {"name": "heritage_id_unique", "kind": "constraint", "label": "Heritage", "property": "id"},
    {"name": "category_name_unique", "kind": "constraint", "label": "Category", "property": "name"},
    {"name": "region_name_unique", "kind": "constraint", "label": "Region", "property": "name"},
    {"name": "level_name_unique", "kind": "constraint", "label": "Level", "property": "name"},
    {"name": "batch_name_unique", "kind": "constraint", "label": "Batch", "property": "name"},
    {"name": "dynasty_name_unique", "kind": "constraint", "label": "Dynasty", "property": "name"},
    {"name": "inheritor_name_index", "kind": "index", "label": "Inheritor", "property": "name"},
    {"name": "location_name_index", "kind": "index", "label": "Location", "property": "name"},
)


def statement_for(schema_object: dict) -> str:
    """渲染单条幂等 DDL；标签与属性只来自 :data:`SCHEMA_OBJECTS` 常量。"""
    kind = schema_object["kind"]
    token = _KIND_TOKEN[kind]
    label = schema_object["label"]
    prop = schema_object["property"]
    name = schema_object["name"]
    if kind == "constraint":
        body = f"FOR (n:{label}) REQUIRE n.{prop} IS UNIQUE"
    elif kind == "index":
        body = f"FOR (n:{label}) ON (n.{prop})"
    else:
        raise ValueError("未知的 schema 对象类型")
    return f"CREATE {token} {name} IF NOT EXISTS {body}"


def ensure_schema(driver) -> dict:
    """按固定清单执行幂等 DDL；返回 ``{"applied": [...], "failed": [...]}``。

    逐条独立执行：一条失败（例如存量数据违反唯一性）不阻断其余对象，
    失败名单进入返回值由调用方决策，不抛异常。
    """
    applied: list[str] = []
    failed: list[str] = []
    with driver.session() as session:
        for schema_object in SCHEMA_OBJECTS:
            try:
                session.run(statement_for(schema_object)).consume()
                applied.append(schema_object["name"])
            except Exception:
                failed.append(schema_object["name"])
    return {"applied": applied, "failed": failed}


def preview_schema(driver) -> dict:
    """只读对账：对比计划清单与图谱现有约束/索引，报告缺失与已存在。"""
    with driver.session() as session:
        existing = {record["name"] for record in session.run("SHOW CONSTRAINTS")}
        existing |= {record["name"] for record in session.run("SHOW INDEXES")}
    return {
        "present": [obj["name"] for obj in SCHEMA_OBJECTS if obj["name"] in existing],
        "missing": [obj["name"] for obj in SCHEMA_OBJECTS if obj["name"] not in existing],
    }
