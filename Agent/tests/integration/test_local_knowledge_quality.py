"""Opt-in local knowledge probes; synthetic queries, no model API or publication.

The corpus probe opens an explicitly selected existing collection. Graph writes
use synthetic nodes inside a transaction that is always rolled back.
"""
import json
import logging
import os
from pathlib import Path
from uuid import uuid4

import pytest


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("AGENT_TEST_KNOWLEDGE_COLLECTION"), reason="select an existing local collection explicitly")
async def test_local_retrieval_quality():
    from Agent.infrastructure.local_environment import load_local_dev_environment
    from Agent.knowledge.indexes.bge_embedding import LocalBgeEmbeddingProvider
    from Agent.knowledge.indexes.chroma_index import ChromaVectorIndex
    from Agent.knowledge.retrieval.corpus_retrieval import CorpusKnowledgeRetriever
    from Agent.knowledge.protocols import RetrievalRequest, RetrievalMode

    env = load_local_dev_environment()
    index = ChromaVectorIndex(persist_dir=env["AGENT_DEV_KNOWLEDGE_PERSIST_DIR"],
                              collection=os.environ["AGENT_TEST_KNOWLEDGE_COLLECTION"])
    count_before = await index.count()
    provider = LocalBgeEmbeddingProvider(env["AGENT_DEV_KNOWLEDGE_MODEL_PATH"])
    cases = json.loads((Path(__file__).parents[1] / "fixtures/knowledge/retrieval_cases.json").read_text(encoding="utf-8"))
    outcomes = []
    try:
        retrieval = CorpusKnowledgeRetriever(embedding_provider=provider, index=index)
        for case in cases:
            result = await retrieval.retrieve(RetrievalRequest(query=case["query"], mode=RetrievalMode.VECTOR, top_k=5))
            ids = {e.heritage_id for e in result.evidence}
            hit = bool(ids & set(case["expected_ids"])) if case["expected_ids"] else not ids
            text = " ".join(e.content for e in result.evidence)
            hit = hit and all(term in text for term in case.get("required_terms", []))
            outcomes.append((case["group"], hit))
        metrics = {group: {"count": len(rows := [hit for key, hit in outcomes if key == group]), "hits": sum(rows)}
                   for group in sorted({group for group, _ in outcomes})}
        logging.getLogger(__name__).info("Local corpus quality: %s", metrics)
        for group in ("project_name", "alias", "terminology", "out_of_domain"):
            assert metrics[group]["hits"] == metrics[group]["count"], metrics
        # 已知边界：隐喻问法可能保守空召回；本组校准门为 3/4，单列报告。
        assert metrics["paraphrase"]["hits"] >= 3, metrics
        assert await index.count() == count_before
    finally:
        provider.close()


@pytest.mark.skipif(os.getenv("AGENT_TEST_LOCAL_GRAPH") != "1", reason="explicit local graph transaction probe")
def test_graph_reconciliation_preserves_manual_and_history_links():
    from Agent.infrastructure.local_environment import load_local_dev_environment
    from Agent.infrastructure.knowledge_graph import create_local_neo4j_driver
    from Agent.infrastructure.knowledge_graph.sync_service import HeritageGraphSynchronizer

    driver = create_local_neo4j_driver(load_local_dev_environment(maintenance=True))
    identity = int(uuid4().hex[:12], 16)
    prefix = f"test-{identity}"
    try:
        from Agent.infrastructure.knowledge_graph import load_graph_reader
        reader = load_graph_reader(load_local_dev_environment())
        assert reader.query(mode="region", subject=prefix) == []
        with driver.session() as session:
            with session.begin_transaction() as tx:
                tx.run("""
                    CREATE (h:Heritage {id: $id, name: $name, category: 'current'})
                    CREATE (a:Category {name: 'old'}), (b:Category {name: 'manual'}),
                           (c:Category {name: 'history'}), (d:Category {name: 'current'})
                    CREATE (h)-[:BELONGS_TO]->(a),
                           (h)-[:BELONGS_TO {managed_by: 'manual'}]->(b),
                           (h)-[:BELONGS_TO {valid_until: '2000'}]->(c),
                           (h)-[:BELONGS_TO {managed_by: 'heritage_import'}]->(d)
                """, id=identity, name=prefix).consume()

                class TransactionDriver:
                    def session(self, **kwargs): return self
                    def __enter__(self): return self
                    def __exit__(self, *args): pass
                    def run(self, query, **params): return tx.run(query, **params)
                    def execute_write(self, work): return work(tx)
                    def execute_read(self, work): return work(tx)
                    def close(self): pass

                sync = HeritageGraphSynchronizer(TransactionDriver())
                rows = [{"id": identity, "category": "current"}]
                changes = sync.obsolete_current_relations(rows)
                assert [change["obsolete"] for change in changes] == ["old"]
                assert sync.remove_obsolete_current_relations(changes) == 1
                assert sync.obsolete_current_relations(rows) == []
                remaining = tx.run("MATCH (:Heritage {id:$id})-[:BELONGS_TO]->(c) RETURN c.name AS name", id=identity)
                assert {row["name"] for row in remaining} == {"current", "manual", "history"}
                # Name-only teacher references preserve previously imported properties.
                tx.run("CREATE (:Inheritor {name:$name, bio:'keep biography', level:'reviewed'})", name=prefix).consume()
                sync.upsert_inheritor_people({identity: [{"name": prefix + "-student", "teacher": prefix}]})
                person = tx.run("MATCH (p:Inheritor {name:$name}) RETURN p.bio AS bio, p.level AS level", name=prefix).single()
                assert dict(person) == {"bio": "keep biography", "level": "reviewed"}
                from Agent.infrastructure.knowledge_graph import Neo4jHeritageGraphReader
                reader = Neo4jHeritageGraphReader(uri="bolt://synthetic", username="test", password="test",
                                                  driver_factory=lambda *args, **kwargs: TransactionDriver())
                lineage = reader.query(mode="lineage", heritage_id=identity)
                assert len(lineage) == 1 and lineage[0]["path"] == [prefix + "-student", prefix]
                tx.rollback()
            assert session.run("MATCH (h:Heritage {id:$id}) RETURN count(h) AS n", id=identity).single()["n"] == 0
    finally:
        driver.close()
