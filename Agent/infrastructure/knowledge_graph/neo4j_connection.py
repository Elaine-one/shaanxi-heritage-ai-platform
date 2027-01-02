"""Explicit Neo4j driver construction for local maintenance commands."""

from __future__ import annotations

from Agent.infrastructure.local_environment import load_local_dev_environment


def create_local_neo4j_driver(env: dict[str, str] | None = None):
    values = load_local_dev_environment(env)
    settings = {key: (values.get(key) or "").strip() for key in
                ("NEO4J_URI", "NEO4J_USER", "NEO4J_PASSWORD")}
    if not all(settings.values()):
        raise RuntimeError("NEO4J_URI、NEO4J_USER、NEO4J_PASSWORD 配置不完整")
    from neo4j import GraphDatabase

    driver = GraphDatabase.driver(settings["NEO4J_URI"],
                                  auth=(settings["NEO4J_USER"], settings["NEO4J_PASSWORD"]))
    try:
        driver.verify_connectivity()
    except Exception as exc:
        driver.close()
        raise RuntimeError("Neo4j 连接验证失败") from exc
    return driver
