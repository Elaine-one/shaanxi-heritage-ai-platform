"""Narrow, read-only Neo4j adapter for the existing heritage graph.

The graph is a derived knowledge asset, not the business source of truth.
This adapter only reads known query shapes; it never accepts Cypher from a
model. Driver reuse is opt-in and scoped to one explicitly closed reader.
"""

from __future__ import annotations

from threading import Lock

from Agent.knowledge.ingestion.catalog_snapshot import read_catalog

from .graph_references import attach_references
from .project_search import entry_conditions, project_query
from .query_contract import PROJECT_QUERIES, validate_query


class GraphReadError(RuntimeError):
    """Graph unavailable or malformed query input (safe public message only)."""


_QUERIES = {
    "dynasty": """
        MATCH (h:Heritage)-[:ORIGINATED_IN]->(d:Dynasty {name: $subject})
        WHERE coalesce(h.delisted, false) = false
        RETURN h.id AS id, h.name AS name, h.category AS category,
               h.region AS region, h.level AS level
        ORDER BY h.name, h.id LIMIT $limit
    """,
    "timeline": """
        MATCH (h:Heritage)-[:ORIGINATED_IN]->(d:Dynasty)
        WHERE d.start_year IS NOT NULL AND coalesce(h.delisted, false) = false
        RETURN h.id AS id, h.name AS name, h.category AS category,
               h.region AS region, h.level AS level,
               d.name AS dynasty, d.start_year AS dynasty_start
        ORDER BY d.start_year, h.name, h.id LIMIT $limit
    """,
    "project_dynasties": """
        MATCH (h:Heritage {id: $heritage_id})-[:ORIGINATED_IN]->(d:Dynasty)
        WHERE coalesce(h.delisted, false) = false
        RETURN d.name AS name, d.start_year AS start_year,
               d.end_year AS end_year, d.capital AS capital
        ORDER BY d.start_year, d.name LIMIT $limit
    """,
    "related_category": """
        MATCH (h1:Heritage {id: $heritage_id})-[:BELONGS_TO]->(c:Category)<-[:BELONGS_TO]-(h2:Heritage)
        WHERE h1 <> h2 AND coalesce(h1.delisted, false) = false
          AND c.name = h1.category AND c.name = h2.category
          AND coalesce(h2.delisted, false) = false
        RETURN DISTINCT h2.id AS id, h2.name AS name, h2.category AS category,
               h2.region AS region, h2.level AS level
        ORDER BY h2.name, h2.id LIMIT $limit
    """,
    "related_region": """
        MATCH (h1:Heritage {id: $heritage_id}), (h2:Heritage)
        WHERE h1 <> h2 AND coalesce(h1.delisted, false) = false AND coalesce(h2.delisted, false) = false
          AND (any(city IN h1.cities WHERE city IN h2.cities) OR
               EXISTS { MATCH (h1)-[:LOCATED_AT]->(:Region)<-[:LOCATED_AT]-(h2) })
        RETURN DISTINCT h2.id AS id, h2.name AS name, h2.category AS category,
               h2.region AS region, h2.level AS level
        ORDER BY h2.name, h2.id LIMIT $limit
    """,
    "related_level": """
        MATCH (h1:Heritage {id: $heritage_id})-[:HAS_LEVEL]->(l:Level)<-[:HAS_LEVEL]-(h2:Heritage)
        WHERE h1 <> h2 AND coalesce(h1.delisted, false) = false AND coalesce(h2.delisted, false) = false
        RETURN h2.id AS id, h2.name AS name, h2.category AS category,
               h2.region AS region, h2.level AS level, collect(DISTINCT l.name) AS common_levels
        ORDER BY h2.name, h2.id LIMIT $limit
    """,
    "inheritors": """
        MATCH (h:Heritage {id: $heritage_id})-[d:HAS_INHERITOR]->(p:Person)
        WHERE coalesce(h.delisted, false) = false AND {filters}
        RETURN p.key AS entity_key, d.role AS designation_role, p.name AS name, d.level AS level, d.batch AS batch,
               d.number AS number, d.recognition_id AS recognition_id, p.bio AS biography
        ORDER BY p.name, p.key, d.role, d.recognition_id, d.level, d.number, d.batch LIMIT $limit
    """,
    "recognitions": """
        MATCH (h:Heritage {id:$heritage_id})-[:LISTED_AS]->(r:Recognition)
        WHERE coalesce(h.delisted, false) = false AND {filters}
        RETURN r.key AS entity_key, r.id AS recognition_id, r.name AS name, r.level AS level, r.year AS year, r.batch AS batch,
               r.number AS number, r.entry_type AS entry_type, r.list_name AS list_name, r.category AS category,
               r.applicants AS applicants, r.protection_units_at_source AS protection_units,
               r.protection_pairs AS protection_pairs
        ORDER BY r.year, r.key LIMIT $limit
    """,
    "people": """
        MATCH (h:Heritage {id:$heritage_id})-[r:INVOLVES]->(p:Person)
        WHERE coalesce(h.delisted, false) = false AND {filters}
        RETURN p.key AS entity_key, p.name AS name, r.role AS role, p.bio AS biography
        ORDER BY p.name, p.key, r.role LIMIT $limit
    """,
    "organizations": """
        MATCH (h:Heritage {id:$heritage_id})-[r:HAS_ORGANIZATION]->(o:Organization)
        WHERE coalesce(h.delisted, false) = false AND {filters}
        RETURN o.key AS entity_key, o.name AS name, r.role AS role, r.description AS description
        ORDER BY o.name, o.key, r.role LIMIT $limit
    """,
    "places": """
        MATCH (h:Heritage {id:$heritage_id})-[r:HAS_PLACE]->(p:Place)
        WHERE coalesce(h.delisted, false) = false AND {filters}
        RETURN p.key AS entity_key, p.name AS name, r.kind AS kind, r.address AS address,
               r.visit_status AS visit_status, r.navigation AS navigation
        ORDER BY p.name, p.key LIMIT $limit
    """,
    "lineage": """
        MATCH (h:Heritage {id: $heritage_id})-[:HAS_INHERITOR]->(p:Inheritor)
        WHERE coalesce(h.delisted, false) = false
        MATCH chain=(p)-[:STUDIED_UNDER*1..3]->(teacher:Inheritor)
        RETURN p.name AS inheritor, teacher.name AS teacher,
               [person IN nodes(chain) | person.name] AS path
        ORDER BY p.name, length(chain), teacher.name, path LIMIT $limit
    """,
}


class Neo4jHeritageGraphReader:
    """Execute a fixed, parameterized, read-only heritage graph query."""

    def __init__(self, *, uri: str, username: str, password: str,
                 driver_factory=None, catalog_path=None, reuse_driver: bool = False) -> None:
        if not all(isinstance(v, str) and v.strip() for v in (uri, username, password)):
            raise ValueError("Neo4j 配置不完整")
        self._uri = uri.strip()
        self._username = username.strip()
        self._password = password
        # Keep canonical server import/startup independent of the optional
        # Neo4j driver; it is imported only when a configured graph is queried.
        self._driver_factory = driver_factory
        self._catalog_path = catalog_path
        self._reuse_driver = reuse_driver
        self._lock = Lock()
        self._driver = None
        self._active = 0
        self._closed = False

    def _acquire_driver(self):
        with self._lock:
            if self._closed:
                raise GraphReadError("图谱读取器已关闭")
            driver = self._driver
            if driver is None:
                factory = self._driver_factory
                if factory is None:
                    from neo4j import GraphDatabase
                    factory = GraphDatabase.driver
                driver = factory(self._uri, auth=(self._username, self._password))
                if self._reuse_driver:
                    self._driver = driver
            self._active += 1
            return driver

    def close(self) -> None:
        """停止接收新读。若仍有在途会话，由最后退出的读者关闭共享驱动。"""
        with self._lock:
            self._closed = True
            if self._active or self._driver is None:
                return
            driver, self._driver = self._driver, None
        try:
            driver.close()
        except Exception as exc:
            raise GraphReadError("知识图谱连接关闭失败") from exc

    def query(self, *, mode: str, limit: int = 10, offset: int = 0,
              lookahead: bool = False, **conditions) -> list[dict]:
        args = validate_query(mode, {**conditions, "limit": limit, "offset": offset})
        if mode == "region":
            args["region"] = args.pop("subject")
            return self.read_projects(**args, region_only=True, lookahead=lookahead)
        query_key = "related_" + args["relation"] if mode == "related" else mode
        if query_key not in _QUERIES:
            raise ValueError("图谱查询类型不支持")
        query = _QUERIES[query_key]
        checks = []
        if mode == "recognitions":
            checks.append(entry_conditions(args))
        if "person" in args:
            checks.append("p.name CONTAINS $person")
        if "organization" in args:
            checks.append("o.name CONTAINS $organization")
        if "place" in args:
            checks.append("p.name CONTAINS $place")
        if "role" in args:
            checks.append("r.role = $role")
        if mode == "inheritors":
            if "level" in args:
                checks.append("d.level = $level")
            if "batch" in args:
                checks.append("d.batch = $batch")
        query = query.replace("{filters}", " AND ".join(checks) or "true")
        args.pop("relation", None)
        if offset:
            query = query.replace("LIMIT $limit", "SKIP $offset LIMIT $limit")
        else:
            args.pop("offset")
        if lookahead:
            args["limit"] += 1
        return self._read(query, args, source_mode=mode if lookahead else None)

    def read_projects(self, *, ids=None, name=None, category=None, region=None,
                      limit=200, include_delisted=False, offset=0, lookahead=False,
                      region_only=False, **conditions) -> list[dict]:
        """Read curated rows. An extra bounded row indicates a following page."""
        if type(limit) is not int or not 1 <= limit <= 2000:
            raise ValueError("项目查询上限不合法")
        if not isinstance(include_delisted, bool):
            raise ValueError("include_delisted 必须是布尔值")
        if ids is not None and (not isinstance(ids, (list, tuple)) or len(ids) > 2000
                or any(type(key) is not int or not 0 < key < 2**63 for key in ids)):
            raise ValueError("非遗项目编号无效")
        if type(offset) is not int or not 0 <= offset <= 100000 or "heritage_id" in conditions:
            raise ValueError("项目分页或筛选条件无效")
        filters = {k: v for k, v in {"name": name, "category": category, "region": region}.items() if v is not None}
        filters.update(conditions)
        if filters:
            filters = validate_query("projects", filters)
        if offset:
            filters["offset"] = offset
        args = {"ids": ids, "name": None, "category": None, "region": None,
                "limit": limit + int(lookahead), **filters}
        query = project_query(args, include_delisted=include_delisted, region_only=region_only)
        source_mode = "region" if region_only else "projects"
        return self._read(query, args, source_mode=source_mode if lookahead else None)

    def project_ids(self) -> tuple[str, ...]:
        rows = self._read(
            "MATCH (h:Heritage) WHERE coalesce(h.delisted, false) = false "
            "RETURN h.id AS id ORDER BY h.id", {})
        return tuple(f"heritage-{row['id']}" for row in rows
                     if isinstance(row.get("id"), int) and not isinstance(row["id"], bool) and row["id"] > 0)

    def _read(self, query, params, *, source_mode=None) -> list[dict]:
        driver = None
        try:
            driver = self._acquire_driver()
            with driver.session(default_access_mode="READ") as session:
                catalog = read_catalog(self._catalog_path) if self._catalog_path else None
                expected = catalog["digest"] if catalog else None

                def check_release(tx):
                    if expected:
                        row = tx.run("MATCH (m:CatalogRelease {key:'published'}) RETURN m.digest AS digest").single()
                        if not row or row["digest"] != expected:
                            raise GraphReadError("图谱和发布目录不一致")

                def query_at_release(tx):
                    # 两次读之间可能发生并发发布，消费完记录后再确认一次。
                    check_release(tx)
                    records = list(tx.run(query, **params))
                    check_release(tx)
                    return records

                records = session.execute_read(query_at_release)
                if expected and read_catalog(self._catalog_path)["digest"] != expected:
                    raise GraphReadError("目录已变更")
            rows = [dict(record) for record in records]
            if source_mode and catalog:
                attach_references(rows, catalog, source_mode, params)
            elif catalog:
                identities = {p["id"]: p["public_id"] for p in catalog["projects"]}
                for row in rows:
                    if "project" in row:
                        item = row["project"]
                        identity = identities[item["id"]]
                        if item.get("public_id", identity) != identity:
                            raise GraphReadError("项目标识与目录不一致")
            return rows
        except Exception as exc:
            raise GraphReadError("知识图谱暂时无法查询") from exc
        finally:
            if driver is not None:
                with self._lock:
                    self._active -= 1
                    draining = self._closed and not self._active
                if self._reuse_driver:
                    if draining:
                        self.close()
                else:
                    try:
                        driver.close()
                    except Exception as exc:
                        raise GraphReadError("知识图谱暂时无法查询") from exc


def load_graph_reader(env: dict[str, str], *, reuse_driver: bool = False) -> Neo4jHeritageGraphReader | None:
    """复用时调用方须在同一进程内按配置持有读取器，退出时显式 close。"""
    names = ("NEO4J_URI", "NEO4J_USER", "NEO4J_PASSWORD")
    values = {name: (env.get(name) or "").strip() for name in names}
    configured = [value for value in values.values() if value]
    if not configured:
        return None
    if len(configured) != len(names):
        raise ValueError("Neo4j 图谱配置必须三项同时提供")
    if not (env.get("AGENT_CATALOG_SNAPSHOT") or "").strip():
        raise ValueError("启用图谱时须配置 AGENT_CATALOG_SNAPSHOT")
    return Neo4jHeritageGraphReader(
        uri=values["NEO4J_URI"], username=values["NEO4J_USER"],
        password=values["NEO4J_PASSWORD"], catalog_path=env.get("AGENT_CATALOG_SNAPSHOT"),
        reuse_driver=reuse_driver,
    )
