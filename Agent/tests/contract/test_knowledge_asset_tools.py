""" contracts for canonical graph/RAG query and graph projection upkeep."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from Agent.tools.knowledge_tools import (
    build_graph_tool,
    build_rag_tool,
    load_graph_reader,
)
from Agent.bootstrap.dev_server import _load_dev_graph_read_tools
from Agent.infrastructure.knowledge_graph.neo4j_reader import (
    GraphReadError,
    Neo4jHeritageGraphReader,
)
from Agent.infrastructure.knowledge_graph.sync_service import HeritageGraphSynchronizer
from Agent.knowledge.protocols import (
    EvidenceStatus,
    KnowledgeEvidence,
    RetrievalMode,
    RetrievalResult,
)
from Agent.runtime.execution.errors import HarnessRuntimeError


class _Tx:
    def __init__(self, rows):
        self.rows = rows
        self.query = None
        self.params = None

    def run(self, query, **params):
        self.query = query
        self.params = params
        return self.rows


class _Session:
    def __init__(self, rows):
        self.tx = _Tx(rows)
        self.access_mode = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute_read(self, callback):
        return callback(self.tx)


class _Driver:
    def __init__(self, rows):
        self.session_value = _Session(rows)
        self.closed = False

    def session(self, *, default_access_mode):
        self.session_value.access_mode = default_access_mode
        return self.session_value

    def close(self):
        self.closed = True


def test_graph_reader_runs_allowlisted_parameterized_query_and_closes_driver():
    driver = _Driver([{"name": "唐"}])
    calls = []
    reader = Neo4jHeritageGraphReader(
        uri="bolt://graph", username="reader", password="secret",
        driver_factory=lambda *args, **kwargs: (calls.append((args, kwargs)) or driver),
    )

    rows = reader.query(mode="dynasty", subject="唐", limit=4)

    assert rows == [{"name": "唐"}]
    assert driver.closed
    assert driver.session_value.tx.params == {"subject": "唐", "limit": 4}
    assert "ORIGINATED_IN" in driver.session_value.tx.query
    assert "唐" not in driver.session_value.tx.query


def test_graph_reader_rejects_unbounded_or_unknown_query_before_connecting():
    called = False

    def factory(*args, **kwargs):
        nonlocal called
        called = True
        return _Driver([])

    reader = Neo4jHeritageGraphReader(
        uri="bolt://graph", username="reader", password="secret",
        driver_factory=factory,
    )
    with pytest.raises(ValueError):
        reader.query(mode="arbitrary_cypher", subject="RETURN 1")
    with pytest.raises(ValueError):
        reader.query(mode="timeline", limit=100000)
    assert not called


def test_graph_tool_validates_heritage_ids_and_passes_related_query():
    calls = []
    reader = SimpleNamespace(query=lambda **kwargs: (calls.append(kwargs) or [{"id": 7}]))
    tool = build_graph_tool(reader)

    result = asyncio.run(tool.func(
        mode="related", heritage_id="heritage-7", relation="level", limit=3,
    ))
    assert result["count"] == 1
    assert calls == [{"mode": "related", "subject": "", "heritage_id": 7,
                      "relation": "level", "limit": 3}]
    with pytest.raises(HarnessRuntimeError):
        asyncio.run(tool.func(mode="related", heritage_id="not-an-id", relation="level"))


def test_rag_tool_returns_published_evidence_with_thread_context():
    requests = []
    evidence = KnowledgeEvidence(
        source_type="vector", heritage_id="heritage-4", content="工艺资料",
        provenance={"doc_id": "doc-1", "chunk_id": "chunk-2", "scope": "public"},
        score=0.9, status=EvidenceStatus.FRESH,
    )

    class _Retrieval:
        async def retrieve(self, request):
            requests.append(request)
            return RetrievalResult(
                evidence=(evidence,), status=EvidenceStatus.FRESH,
                requested_mode=RetrievalMode.VECTOR,
            )

    composition = SimpleNamespace(deps=SimpleNamespace(knowledge_retrieval=_Retrieval()))
    tool = build_rag_tool(lambda: composition)
    result = asyncio.run(tool.func(
        query="锔瓷技艺", top_k=2, actor_user_id="user-1", thread_id="thread-1",
    ))
    assert result["count"] == 1
    assert result["evidence"][0]["provenance"]["doc_id"] == "doc-1"
    assert requests[0].thread_id == "thread-1"
    assert requests[0].mode is RetrievalMode.VECTOR


def test_graph_reader_failure_is_safe_and_sync_is_non_destructive():
    def fail_factory(*args, **kwargs):
        raise OSError("credentials must not leak")

    reader = Neo4jHeritageGraphReader(
        uri="bolt://graph", username="reader", password="secret",
        driver_factory=fail_factory,
    )
    with pytest.raises(GraphReadError, match="知识图谱暂时无法查询") as caught:
        reader.query(mode="timeline")
    assert "credentials" not in str(caught.value)

    class _Session:
        def __init__(self, driver): self.driver = driver
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def run(self, query, **params):
            self.driver.calls.append((query, params))
            if self.driver.fail_query and self.driver.fail_query in query:
                raise OSError("credentials must not leak")
            return self
        def consume(self): return None

    class _Driver:
        def __init__(self): self.calls, self.fail_query = [], None
        def session(self): return _Session(self)

    graph = _Driver()
    row = {
        "id": 4, "name": "项目", "category": "技艺", "region": "西安",
        "level": "国家级", "batch": "第一批", "description": "", "history": "唐朝",
        "latitude": None, "longitude": None,
    }
    summary = HeritageGraphSynchronizer(graph).sync([row])
    assert summary.heritage_nodes_written == 1
    # 文本词面命中只记为 MENTIONS_DYNASTY（mention_only），绝不冒充起源。
    assert summary.originated_in_relations == 0
    assert summary.mentions_relations == 1
    assert all("MERGE" in query for query, _ in graph.calls)
    assert not any("ORIGINATED_IN" in query for query, _ in graph.calls)
    assert all("MENTIONS_DYNASTY" not in query or "mention_only" in query
               for query, _ in graph.calls)
    assert not any(token in query.upper() for query, _ in graph.calls for token in (" DELETE ", " DROP ", "DETACH DELETE"))
    assert not any("NEAR" in query for query, _ in graph.calls)

    # A repeated sync is the same upsert projection; it does not switch to a destructive rebuild.
    first_count = len(graph.calls)
    repeat = HeritageGraphSynchronizer(graph).sync([row])
    assert repeat.failed_heritage_ids == ()
    assert len(graph.calls) == first_count * 2

    # A swallowed driver exception must be visible in the summary and command exit status.
    graph.fail_query = "MERGE (h:Heritage"
    failed = HeritageGraphSynchronizer(graph).sync([row])
    assert failed.failed_heritage_ids == (4,)
    assert failed.failed_operations
    assert "credentials" not in repr(failed)


def test_every_heritage_property_written_is_read_from_source():
    """写入器 SET 的每个 Heritage 属性都必须由同步源读出。

 否则该属性会被写成空值（``row.get(name, "")`` 的默认值）——这是真实
 发生过的缺陷：写入器设置 ``h.pinyin_name``，而源列清单缺 ``pinyin_name``，
 同步一次即把 32 个节点的拼音属性全部清空。
 """
    import re
    import inspect
    from Agent.infrastructure.knowledge_graph import sync_service
    from Agent.infrastructure.knowledge_graph.mysql_sync_source import SYNC_COLUMNS

    written = set(re.findall(r"h\.(\w+)\s*=\s*\$", inspect.getsource(sync_service)))
    assert written, "未从写入器解析到任何属性赋值——测试本身失效，需更新解析方式"
    missing = sorted(written - set(SYNC_COLUMNS))
    assert not missing, (
        f"同步源未读取这些会被写入的属性，同步会将其写成空值: {missing}"
    )


def test_graph_sync_writer_has_no_legacy_graph_facade_dependency():
    import ast
    import inspect
    from Agent.infrastructure.knowledge_graph import sync_service

    tree = ast.parse(inspect.getsource(sync_service))
    imported_modules = {
        node.module for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    }
    imported_modules.update(
        alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
        for alias in node.names
    )
    assert "Agent.memory.knowledge_graph" not in imported_modules

    from Agent.scripts import sync_heritage_graph
    command_source = inspect.getsource(sync_heritage_graph)
    assert "Agent.bootstrap.dev_server" not in command_source
    assert "Agent.infrastructure.local_environment" in command_source


def test_legacy_maintenance_scripts_use_new_pure_text_extractors():
    from pathlib import Path
    from Agent.infrastructure.knowledge_graph.sync_service import (
        build_dynasty_verify_prompt, match_dynasties, parse_inheritors,
    )

    assert match_dynasties("该技艺兴于唐宋时期") == {"唐", "宋"}
    parsed = parse_inheritors("刘延河(1960—,男,国家级代表性传承人)")
    assert parsed == [{
        "name": "刘延河", "level": "国家级", "birth_year": None, "death_year": None,
        "status": "健在", "gender": "男", "generation": None,
        "bio": "1960—,男,国家级代表性传承人", "teacher": None,
    }]
    assert "【历史渊源文本】" in build_dynasty_verify_prompt("唐代", {"唐"})

    root = Path(__file__).resolve().parents[3]
    dynasty_script = (root / "scripts" / "match_dynasties.py").read_text(encoding="utf-8")
    inheritor_script = (root / "scripts" / "llm_verify_inheritors.py").read_text(encoding="utf-8")
    preview_script = (root / "scripts" / "extract_and_import_inheritors.py").read_text(encoding="utf-8")
    assert "memory.knowledge_graph.dynasty" not in dynasty_script
    assert "memory.knowledge_graph.inheritor" not in inheritor_script
    assert "kg.parse_inheritors_from_text" not in preview_script
    assert "models.llm_factory" not in dynasty_script + inheritor_script
    assert "sync_verified_dynasties" in dynasty_script
    assert "upsert_inheritor_people" in inheritor_script
    assert "sync_inheritors" in preview_script


def test_graph_maintenance_writer_upserts_reviewed_inheritors_and_dynasties():
    class _Session:
        def __init__(self, driver): self.driver = driver
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def run(self, query, **params):
            self.driver.calls.append((query, params))
            return self
        def consume(self): return None
        def single(self): return {"relation_id": "edge-1"}

    class _Driver:
        def __init__(self): self.calls = []
        def session(self): return _Session(self)

    driver = _Driver()
    writer = HeritageGraphSynchronizer(driver)
    inheritors = writer.upsert_inheritor_people({
        4: [{"name": "刘延河", "level": "国家级", "teacher": "张师傅"}]
    })
    # ORIGINATED_IN 只接受显式审核记录（含来源与审核时间）；裸朝代名列表已停用。
    dynasties = writer.sync_verified_dynasties([{
        "heritage_id": 4, "dynasty": "唐", "source": "registry#1",
        "verified_at": "2026-12-20T00:00:00+00:00", "certainty": "verified",
    }])

    assert inheritors == {
        "inheritor_nodes": 1, "has_inheritor_relations": 1,
        "studied_under_relations": 1, "failed_operations": 0,
    }
    assert dynasties == {
        "dynasty_nodes": 1, "originated_in_relations": 1,
        "failed_operations": 0,
    }
    origin_query, origin_params = next(
        (query, params) for query, params in driver.calls if "ORIGINATED_IN" in query)
    assert "certainty = 'verified'" in origin_query
    assert origin_params["origin_source"] == "registry#1"
    with pytest.raises(ValueError, match="审核记录"):
        writer.sync_verified_dynasties({4: ["唐", "伪造朝代"]})
    assert all("MERGE" in query for query, _ in driver.calls)
    assert all("DELETE" not in query.upper() and "DROP" not in query.upper()
               for query, _ in driver.calls)


def test_graph_tool_configuration_is_all_or_none():
    assert load_graph_reader({}) is None
    with pytest.raises(ValueError, match="必须三项同时提供"):
        load_graph_reader({"NEO4J_URI": "bolt://graph"})
    bundle = _load_dev_graph_read_tools({
        "NEO4J_URI": "bolt://graph", "NEO4J_USER": "readonly",
        "NEO4J_PASSWORD": "secret",
    })
    assert [descriptor.name for descriptor in bundle.descriptors] == [
        "query_heritage_graph",
    ]
    assert [tool.descriptor.name for tool in bundle.tools] == [
        "query_heritage_graph",
    ]
