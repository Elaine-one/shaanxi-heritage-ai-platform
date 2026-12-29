"""Atomic projection into a dedicated Neo4j database from the published catalog.

Only typed public facts create edges. No biographies, prose, coordinates or
co-occurring references are interpreted as kinship, origin or travel evidence.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from Agent.knowledge.ingestion.catalog_snapshot import aliases, require_current_catalog


@dataclass
class Projection:
    nodes: dict
    edges: dict

    @property
    def counts(self):
        return {"nodes": {k: len(v) for k, v in self.nodes.items()},
                "edges": {k: len(v) for k, v in self.edges.items()}}


def project_catalog(data):
    nodes = defaultdict(dict)
    edges = defaultdict(list)

    def node(label, key, **fields):
        if not key:
            raise ValueError(f"{label} 缺少稳定身份")
        identity = f"{label}:{key}"
        row = {"key": identity, **fields}
        if nodes[label].setdefault(identity, row) != row:
            raise ValueError(f"{identity} 共享身份属性冲突")
        return identity

    def link(a, relation, b, **fields):
        edges[relation].append({"from": a, "to": b, "fields": fields})

    news = {article["id"]: node("News", article["id"], title=article["title"],
                                published_on=article.get("publish_date"))
            for article in data["news"]}
    for project in data["projects"]:
        people = project["people"]
        inheritors = [p["name"] for p in people if p.get("designations")]
        regions = [r for r in project["regions"] if r["is_distribution"]]
        cities = [v.strip() for v in project["region"].split("、") if v.strip()]
        h = node("Heritage", project["public_id"], id=project["id"], public_id=project["public_id"],
                 delisted=False,
                 name=project["name"], aliases=aliases(project), category=project["category"],
                 region=project["region"], cities=cities, region_names=list(dict.fromkeys(r["name"] for r in regions)),
                 level=project["level"], description=project["description"],
                 inheritors="、".join(dict.fromkeys(inheritors)),
                 main_image_url=project.get("main_image_url"),
                 gallery_image_urls=project.get("gallery_image_urls") or [])
        if category := project["category"]:
            link(h, "BELONGS_TO", node("Category", category, name=category))
        for level in dict.fromkeys(entry["level"] for entry in project["recognitions"]):
            link(h, "HAS_LEVEL", node("Level", level, name=level))
        for article in project.get("related_news", []):
            link(h, "REPORTED_IN", news[article["id"]])
        for region in project["regions"]:
            relation = "LOCATED_AT" if region["is_distribution"] else "RELATED_AREA"
            link(h, relation, node("Region", region["id"], name=region["name"]),
                 role=region["role"], group_id=region.get("group_id"))
        for entry in project["recognitions"]:
            facts = {k: entry.get(k) for k in ("id", "name", "level", "number", "year", "batch",
                     "entry_type", "list_name", "applicants", "protection_units_at_source", "category")}
            # 配对只取后端已确认的映射，不将两列数组按位置拼接。
            facts["protection_pairs"] = [
                f"{area}：{unit}" for area, unit in (entry.get("protection_pairs") or {}).items()
            ]
            link(h, "LISTED_AS", node("Recognition", entry["id"], **facts))
        for person in people:
            key = node("Person", person["id"], name=person["name"], bio=person.get("description"))
            role = person["relation_type"]
            link(h, "INVOLVES", key, role=role)
            for designation in person.get("designations", []):
                link(h, "HAS_INHERITOR", key, role=role, level=designation["level"],
                     number=designation.get("number"), batch=designation.get("batch"),
                     recognition_id=designation.get("project_recognition_id"))
        for org in project["organizations"]:
            key = node("Organization", org["id"], name=org["name"])
            link(h, "HAS_ORGANIZATION", key, role=org["role"], description=org.get("description"))
        for place in project["places"]:
            key = node("Place", place["id"], name=place["name"])
            link(h, "HAS_PLACE", key, kind=place.get("kind"), address=place.get("address"),
                 visit_status=place.get("visit_status"), navigation=False,
                 organization_id=place.get("organization_id"), region_id=place.get("region_id"))

    return Projection(dict(nodes), dict(edges))


def publish_graph(driver, data, projection, *, catalog_path, force=False):
    """Replace owned factual rows and release pointer together or roll back both."""
    digest = data["digest"]

    def publish(tx):
        # Obtain a write lock before checking ownership and the release guard.
        row = tx.run("""
            MERGE (m:CatalogRelease {key:'published'})
            SET m.locked=true
            RETURN m.digest AS digest
        """).single()
        if tx.run("""
            MATCH (n) WHERE NOT (n:CatalogFact OR n:CatalogRelease)
            RETURN 1 LIMIT 1
        """).single() or tx.run("""
            MATCH ()-[r]->() WHERE NOT coalesce(r.catalog_owned,false)
            RETURN 1 LIMIT 1
        """).single():
            raise ValueError("拒绝改写含其他数据或人工关系的图谱，请指定独立目录图")
        if not force and row["digest"] == digest:
            require_current_catalog(catalog_path, digest)
            return False
        tx.run("MATCH (n:CatalogFact) DETACH DELETE n").consume()
        # Labels and relationship types are fixed in project_catalog, never supplied by end users.
        for label, rows in projection.nodes.items():
            tx.run(f"UNWIND $rows AS row CREATE (n:CatalogFact:{label}) SET n = row",
                   rows=list(rows.values())).consume()
        for kind, rows in projection.edges.items():
            count = tx.run(f"""
                UNWIND $rows AS row
                MATCH (a:CatalogFact {{key:row.from}}), (b:CatalogFact {{key:row.to}})
                CREATE (a)-[r:{kind}]->(b)
                SET r = row.fields, r.catalog_owned=true
                RETURN count(r) AS count
            """, rows=rows).single()["count"]
            if count != len(rows):
                raise ValueError("图谱关系验收失败")
        # 在事务内复核，避免耗时构建完成后覆盖已更新目录的投影。
        require_current_catalog(catalog_path, digest)
        tx.run("""
            MATCH (m:CatalogRelease {key:'published'})
            SET m.digest=$digest, m.updated_at=datetime()
        """, digest=digest).consume()
        return True

    with driver.session() as session:
        session.run("""CREATE CONSTRAINT catalog_fact_key IF NOT EXISTS
                        FOR (n:CatalogFact) REQUIRE n.key IS UNIQUE""").consume()
        session.run("""CREATE CONSTRAINT catalog_release_key IF NOT EXISTS
                        FOR (n:CatalogRelease) REQUIRE n.key IS UNIQUE""").consume()
        return session.execute_write(publish)
