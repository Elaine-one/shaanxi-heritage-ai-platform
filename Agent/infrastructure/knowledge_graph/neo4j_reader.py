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
        RETURN h.id AS id, h.name AS name, h.category AS category,
               h.region AS region, h.level AS level
        ORDER BY h.name LIMIT $limit
    """,
    "timeline": """
        MATCH (h:Heritage)-[:ORIGINATED_IN]->(d:Dynasty)
        WHERE d.start_year IS NOT NULL
        RETURN h.id AS id, h.name AS name, h.category AS category,
               h.region AS region, h.level AS level,
               d.name AS dynasty, d.start_year AS dynasty_start
        ORDER BY d.start_year, h.name LIMIT $limit
    """,
    "project_dynasties": """
        MATCH (h:Heritage {id: $heritage_id})-[:ORIGINATED_IN]->(d:Dynasty)
        RETURN d.name AS name, d.start_year AS start_year,
               d.end_year AS end_year, d.capital AS capital
        ORDER BY d.start_year LIMIT $limit
    """,
    "related_category": """
        MATCH (h1:Heritage {id: $heritage_id})-[:BELONGS_TO]->(c:Category)<-[:BELONGS_TO]-(h2:Heritage)
        WHERE h1 <> h2
        RETURN DISTINCT h2.id AS id, h2.name AS name, h2.category AS category,
               h2.region AS region, h2.level AS level
        ORDER BY h2.name LIMIT $limit
    """,
    "related_region": """
        MATCH (h1:Heritage {id: $heritage_id})-[:LOCATED_AT]->(r:Region)<-[:LOCATED_AT]-(h2:Heritage)
        WHERE h1 <> h2
        RETURN DISTINCT h2.id AS id, h2.name AS name, h2.category AS category,
               h2.region AS region, h2.level AS level
        ORDER BY h2.name LIMIT $limit
    """,
    "related_level": """
        MATCH (h1:Heritage {id: $heritage_id})-[:HAS_LEVEL]->(l:Level)<-[:HAS_LEVEL]-(h2:Heritage)
        WHERE h1 <> h2
        RETURN DISTINCT h2.id AS id, h2.name AS name, h2.category AS category,
               h2.region AS region, h2.level AS level
        ORDER BY h2.name LIMIT $limit
    """,
    "region": """
        MATCH (h:Heritage)-[:LOCATED_AT]->(r:Region)
        OPTIONAL MATCH (r)-[:PART_OF*0..2]->(parent:Region)
        WHERE r.name CONTAINS $subject OR parent.name CONTAINS $subject
        RETURN DISTINCT h.id AS id, h.name AS name, h.category AS category,
               h.level AS level, r.name AS region
        ORDER BY h.name LIMIT $limit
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
        if not 1 <= limit <= 20:
            raise ValueError("返回条数必须在 1 到 20 之间")
        if mode in {"dynasty", "region"} and (not subject or len(subject) > 100):
            raise ValueError("查询条件无效")
        if mode in {"project_dynasties", "related"} and (
            isinstance(heritage_id, bool) or not isinstance(heritage_id, int)
            or heritage_id <= 0
        ):
            raise ValueError("非遗项目编号无效")
        params = {"limit": limit}
        if mode in {"dynasty", "region"}:
            params["subject"] = subject.strip()
        if mode in {"project_dynasties", "related"}:
            params["heritage_id"] = heritage_id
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
        except ValueError:
            raise
        except Exception as exc:
            raise GraphReadError("知识图谱暂时无法查询") from exc
        finally:
            if driver is not None:
                driver.close()
