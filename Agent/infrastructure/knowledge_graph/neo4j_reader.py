"""Narrow, read-only Neo4j adapter for the existing heritage graph.

The graph is a derived knowledge asset, not the business source of truth.
This adapter only reads known query shapes; it never accepts Cypher from a
model and opens/closes its driver per call so the dev server owns no singleton.
"""

from __future__ import annotations

class GraphReadError(RuntimeError):
    """Graph unavailable or malformed query input (safe public message only)."""


_QUERIES = {
    "dynasty": """
        MATCH (h:Heritage)-[:ORIGINATED_IN]->(d:Dynasty {name: $subject})
        WHERE coalesce(h.delisted, false) = false
        RETURN h.id AS id, h.name AS name, h.category AS category,
               h.region AS region, h.level AS level
        ORDER BY h.name LIMIT $limit
    """,
    "timeline": """
        MATCH (h:Heritage)-[:ORIGINATED_IN]->(d:Dynasty)
        WHERE d.start_year IS NOT NULL AND coalesce(h.delisted, false) = false
        RETURN h.id AS id, h.name AS name, h.category AS category,
               h.region AS region, h.level AS level,
               d.name AS dynasty, d.start_year AS dynasty_start
        ORDER BY d.start_year, h.name LIMIT $limit
    """,
    "project_dynasties": """
        MATCH (h:Heritage {id: $heritage_id})-[:ORIGINATED_IN]->(d:Dynasty)
        WHERE coalesce(h.delisted, false) = false
        RETURN d.name AS name, d.start_year AS start_year,
               d.end_year AS end_year, d.capital AS capital
        ORDER BY d.start_year LIMIT $limit
    """,
    "related_category": """
        MATCH (h1:Heritage {id: $heritage_id})-[:BELONGS_TO]->(c:Category)<-[:BELONGS_TO]-(h2:Heritage)
        WHERE h1 <> h2 AND c.name = h1.category AND c.name = h2.category
          AND coalesce(h2.delisted, false) = false
        RETURN DISTINCT h2.id AS id, h2.name AS name, h2.category AS category,
               h2.region AS region, h2.level AS level
        ORDER BY h2.name LIMIT $limit
    """,
    "related_region": """
        MATCH (h1:Heritage {id: $heritage_id})-[:LOCATED_AT]->(r:Region)<-[:LOCATED_AT]-(h2:Heritage)
        WHERE h1 <> h2 AND coalesce(h2.delisted, false) = false
        RETURN DISTINCT h2.id AS id, h2.name AS name, h2.category AS category,
               h2.region AS region, h2.level AS level
        ORDER BY h2.name LIMIT $limit
    """,
    "related_level": """
        MATCH (h1:Heritage {id: $heritage_id})-[:HAS_LEVEL]->(l:Level)<-[:HAS_LEVEL]-(h2:Heritage)
        WHERE h1 <> h2 AND l.name = h1.level AND l.name = h2.level
          AND coalesce(h2.delisted, false) = false
        RETURN DISTINCT h2.id AS id, h2.name AS name, h2.category AS category,
               h2.region AS region, h2.level AS level
        ORDER BY h2.name LIMIT $limit
    """,
    "region": """
        MATCH (h:Heritage)-[:LOCATED_AT]->(r:Region)-[:PART_OF*0..2]->(parent:Region)
        WHERE (r.name CONTAINS $subject OR parent.name CONTAINS $subject)
          AND coalesce(h.delisted, false) = false
        RETURN DISTINCT h.id AS id, h.name AS name, h.category AS category,
               h.level AS level, h.region AS region
        ORDER BY h.name LIMIT $limit
    """,
    "inheritors": """
        MATCH (h:Heritage {id: $heritage_id})-[:HAS_INHERITOR]->(p:Inheritor)
        WHERE coalesce(h.delisted, false) = false
        RETURN p.name AS name, p.level AS level, p.birth_year AS birth_year,
               p.bio AS biography
        ORDER BY p.name LIMIT $limit
    """,
    "lineage": """
        MATCH (h:Heritage {id: $heritage_id})-[:HAS_INHERITOR]->(p:Inheritor)
        WHERE coalesce(h.delisted, false) = false
        MATCH chain=(p)-[:STUDIED_UNDER*1..3]->(teacher:Inheritor)
        RETURN p.name AS inheritor, teacher.name AS teacher,
               [person IN nodes(chain) | person.name] AS path
        ORDER BY p.name, length(chain), teacher.name LIMIT $limit
    """,
}


class Neo4jHeritageGraphReader:
    """Execute a fixed, parameterized, read-only heritage graph query."""

    def __init__(self, *, uri: str, username: str, password: str,
                 driver_factory=None) -> None:
        if not all(isinstance(v, str) and v.strip() for v in (uri, username, password)):
            raise ValueError("Neo4j 配置不完整")
        self._uri = uri.strip()
        self._username = username.strip()
        self._password = password
        # Keep canonical server import/startup independent of the optional
        # Neo4j driver; it is imported only when a configured graph is queried.
        self._driver_factory = driver_factory

    def query(self, *, mode: str, subject: str = "", heritage_id: int | None = None,
              relation: str = "", limit: int = 10) -> list[dict]:
        if mode == "related":
            query_key = f"related_{relation}"
            if relation not in {"category", "region", "level"}:
                raise ValueError("关联类型不支持")
        else:
            query_key = mode
        query = _QUERIES.get(query_key)
        if query is None:
            raise ValueError("图谱查询类型不支持")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
            raise ValueError("返回条数必须在 1 到 20 之间")
        if mode in {"dynasty", "region"} and (not subject or len(subject) > 100):
            raise ValueError("查询条件无效")
        if mode in {"project_dynasties", "related", "inheritors", "lineage"} and (
            isinstance(heritage_id, bool) or not isinstance(heritage_id, int)
            or heritage_id <= 0
        ):
            raise ValueError("非遗项目编号无效")
        params = {"limit": limit}
        if mode in {"dynasty", "region"}:
            params["subject"] = subject.strip()
        if mode in {"project_dynasties", "related", "inheritors", "lineage"}:
            params["heritage_id"] = heritage_id
        return self._read(query, params)

    def read_projects(self, *, ids=None, name=None, category=None, region=None,
                      limit=200, include_delisted=False) -> list[dict]:
        """Read curated project properties; identifiers and filters remain parameters.

        下架项目（``delisted=true``）默认排除——它们不再是当前在架事实；
        显式传 ``include_delisted=True`` 才会返回（供治理/审计用途）。
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 2000:
            raise ValueError("项目查询上限不合法")
        if not isinstance(include_delisted, bool):
            raise ValueError("include_delisted 必须是布尔值")
        if ids is not None and (not isinstance(ids, (list, tuple)) or len(ids) > 2000
                or any(isinstance(key, bool) or not isinstance(key, int) or key <= 0 for key in ids)):
            raise ValueError("非遗项目编号无效")
        for value in (name, category, region):
            if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 32):
                raise ValueError("项目筛选条件无效")
        delisted_filter = "" if include_delisted else "AND coalesce(h.delisted, false) = false\n"
        return self._read(f"""
            MATCH (h:Heritage)
            WHERE ($ids IS NULL OR h.id IN $ids)
              AND ($name IS NULL OR h.name CONTAINS $name)
              AND ($category IS NULL OR h.category CONTAINS $category)
              AND ($region IS NULL OR h.region CONTAINS $region)
              {delisted_filter}RETURN properties(h) AS project ORDER BY h.id LIMIT $limit
        """, {"ids": ids, "name": name, "category": category,
              "region": region, "limit": limit})

    def project_ids(self) -> tuple[str, ...]:
        rows = self._read(
            "MATCH (h:Heritage) WHERE coalesce(h.delisted, false) = false "
            "RETURN h.id AS id ORDER BY h.id", {})
        return tuple(f"heritage-{row['id']}" for row in rows
                     if isinstance(row.get("id"), int) and not isinstance(row["id"], bool) and row["id"] > 0)

    def _read(self, query, params) -> list[dict]:
        driver = None
        try:
            if self._driver_factory is None:
                from neo4j import GraphDatabase, READ_ACCESS
                driver_factory = GraphDatabase.driver
            else:
                driver_factory = self._driver_factory
                READ_ACCESS = "READ"
            driver = driver_factory(
                self._uri, auth=(self._username, self._password),
            )
            with driver.session(default_access_mode=READ_ACCESS) as session:
                records = session.execute_read(
                    lambda tx: list(tx.run(query, **params))
                )
            return [dict(record) for record in records]
        except Exception as exc:
            raise GraphReadError("知识图谱暂时无法查询") from exc
        finally:
            if driver is not None:
                driver.close()

def load_graph_reader(env: dict[str, str]) -> Neo4jHeritageGraphReader | None:
    names = ("NEO4J_URI", "NEO4J_USER", "NEO4J_PASSWORD")
    values = {name: (env.get(name) or "").strip() for name in names}
    configured = [value for value in values.values() if value]
    if not configured:
        return None
    if len(configured) != len(names):
        raise ValueError("Neo4j 图谱配置必须三项同时提供")
    return Neo4jHeritageGraphReader(
        uri=values["NEO4J_URI"], username=values["NEO4J_USER"],
        password=values["NEO4J_PASSWORD"],
    )
