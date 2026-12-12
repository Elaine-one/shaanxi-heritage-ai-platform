# -*- coding: utf-8 -*-
"""B07-C5 MySQL 集成：persistent Harness（真实 heritage_agent_v1 库）的
Run 同样接入新版独立知识检索——synthetic corpus 经内存索引检索出的
evidence 进入模型上下文（KNOWLEDGE 段带 provenance），检索失败按三态②
安全 FAILED（KNOWLEDGE_DEGRADED 固定文案），问答 Profile 白名单经持久化
路径生效。

零触碰核验：迁移账本与代码迁移全集一致且库中不存在任何 knowledge 相关
新表（知识索引正文不落 heritage_agent_v1——独立语料库经显式配置指向
独立路径；C5.4 登记的 kb_* 语料元数据表为独立批次有意 DDL，不在本口径）。

安全边界与既有 MySQL 集成测试一致：精确等于 ``heritage_agent_v1`` 库、
随机前缀、结束定向 DELETE、绝不 TRUNCATE/DROP/ALTER。
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

import pytest

# 复用 contract 层测试替身（仅确定性 fake，不连真实模型）。
_CONTRACT_DIR = Path(__file__).resolve().parents[1] / "contract"
if str(_CONTRACT_DIR) not in sys.path:
    sys.path.insert(0, str(_CONTRACT_DIR))

from Agent.core.contracts import (  # noqa: E402
    ContextSource,
    ErrorCode,
    HarnessDependencies,
    RunStatus,
    for_testing,
    new_thread_id,
)
from Agent.knowledge import (
    ChromaVectorIndex,
    HashingEmbeddingProvider,
    InMemoryKnowledgeRetrieval,
    InMemoryVectorIndex,
    KnowledgeChunk,
    LocalBgeEmbeddingProvider,
    RetrievalRequest,
    RetrievalResult,
    CorpusKnowledgeRetriever,
)
from Agent.bootstrap.composition import build_canonical_persistent_composition
from Agent.runtime import (
    ModelResponse,
    PersistentHeritageHarness,
    StartRunCommand,
    ToolExecutor,
    default_context_assembler,
    default_transcript_resolver,
    heritage_qa_policy,
)
from Agent.threads.models import ThreadMetadata

from _runtime_fakes import FakeModel, catalog_for_executor

_TERMINAL = {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}


def _db_env_ready() -> tuple[bool, str]:
    required = [
        "AGENT_DB_HOST",
        "AGENT_DB_PORT",
        "AGENT_DB_NAME",
        "AGENT_DB_USER",
        "AGENT_DB_PASSWORD",
        "AGENT_DB_POOL_SIZE",
    ]
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        return False, "缺少环境变量: " + ", ".join(missing)
    if os.environ["AGENT_DB_NAME"].strip() != "heritage_agent_v1":
        return False, "AGENT_DB_NAME 不是授权库名 heritage_agent_v1"
    return True, "ok"


_GATE = _db_env_ready()
requires_mysql = pytest.mark.skipif(
    not _GATE[0], reason=f"MySQL 集成测试前置不满足: {_GATE[1]}"
)

pytestmark = [requires_mysql]


@pytest.fixture(scope="module")
def comps():
    from Agent.infrastructure.persistence import (
        PersistenceComponents,
        build_persistence_components,
        load_persistence_config,
    )

    components = build_persistence_components(load_persistence_config())
    assert components.pool.database == "heritage_agent_v1"
    yield components
    components.close()


@pytest.fixture
def user_id() -> str:
    return f"ituser-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def cleanup(comps, user_id):
    """定向清理：登记本测试创建的 thread/run 标识，结束逐一 DELETE；
    绝不 TRUNCATE/DROP/ALTER schema；未登记对象不触碰。"""
    created: dict[str, list[str]] = {"threads": [], "runs": []}
    yield created
    with comps.pool.transaction() as cur:
        for tid in created["threads"]:
            cur.execute(
                "DELETE FROM transcript_messages WHERE thread_id = %s", (tid,))
            cur.execute(
                "DELETE FROM recovery_checkpoints WHERE thread_id = %s", (tid,))
            cur.execute(
                "DELETE FROM runtime_events WHERE thread_id = %s", (tid,))
            from Agent.tests.fixtures.archive_cleanup import clear_fixture_archives
            clear_fixture_archives(cur, thread_id=tid)
            cur.execute("DELETE FROM runs WHERE thread_id = %s", (tid,))
            cur.execute("DELETE FROM threads WHERE thread_id = %s", (tid,))
        for run_id in created["runs"]:
            cur.execute(
                "DELETE FROM runtime_events WHERE run_id = %s", (run_id,))
            from Agent.tests.fixtures.archive_cleanup import clear_fixture_archives
            clear_fixture_archives(cur, run_id=run_id)
            cur.execute("DELETE FROM runs WHERE run_id = %s", (run_id,))


class BoomKnowledgeRetrieval:
    async def retrieve(self, request: RetrievalRequest) -> RetrievalResult:
        raise RuntimeError("vector backend down; /internal/secret")


def _corpus_retriever() -> CorpusKnowledgeRetriever:
    """确定性 synthetic corpus（内存索引；真实语料导入属后续范围）。"""
    embedding = HashingEmbeddingProvider()
    index = InMemoryVectorIndex()
    chunks = [
        KnowledgeChunk(
            chunk_id="c-1", doc_id="d-1", chunk_index=0,
            content="皮影戏起源于汉代，兴于唐宋。",
            metadata={"scope": "public", "heritage_id": "h-1",
                      "title": "皮影戏"},
        ),
    ]

    async def seed():
        vectors = [await embedding.embed_query(c.content) for c in chunks]
        await index.add(chunks, vectors)

    asyncio.run(seed())
    return CorpusKnowledgeRetriever(embedding_provider=embedding, index=index)


def _harness(comps, model, *, knowledge_retrieval=None, profile_policy=None):
    deps = HarnessDependencies(
        limits=for_testing(),
        event_store=comps.event_store,
        tool_catalog=catalog_for_executor(
            ToolExecutor([], default_timeout_seconds=10)
        ),
        context_assembler=default_context_assembler(
            transcript_resolver=default_transcript_resolver(
                thread_repo=comps.thread_store,
                transcript_repo=comps.transcript_store,
            )
        ),
        checkpoint_provider=comps.checkpoint_provider,
        knowledge_retrieval=knowledge_retrieval,
        profile_policy=profile_policy,
    )
    return PersistentHeritageHarness(
        deps=deps,
        run_store=comps.run_store,
        thread_repo=comps.thread_store,
        transcript_repo=comps.transcript_store,
        recovery_store=comps.recovery_store,
        model=model,
        executor=ToolExecutor([], default_timeout_seconds=10),
    )


def _drive(harness, tid, user_id, user_input="皮影戏起源"):
    async def go():
        handle = await harness.start_run(StartRunCommand(
            thread_id=tid, user_input=user_input, actor_user_id=user_id))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5.0
        while True:
            snapshot = await harness.get_run(handle.run_id)
            if snapshot.status in _TERMINAL:
                return handle.run_id, snapshot
            if loop.time() > deadline:
                raise AssertionError("Run 未在 5s 内到达终态")
            await asyncio.sleep(0.02)

    return asyncio.run(go())


def _knowledge_sections(context):
    return [
        s for s in context.sections if s["source"] == ContextSource.KNOWLEDGE
    ]


class TestMySqlKnowledgeBinding:
    def test_persistent_run_retrieves_evidence_into_model_context(
        self, comps, user_id, cleanup,
    ):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(ThreadMetadata(thread_id=tid, user_id=user_id))
        captured = []
        model = FakeModel(
            [ModelResponse(content="已引用知识回答。", done=True, token_usage=1)],
            on_step=lambda r: captured.append(r),
        )
        harness = _harness(
            comps, model, knowledge_retrieval=_corpus_retriever(),
        )
        run_id, final = _drive(harness, tid, user_id)
        cleanup["runs"].append(run_id)
        assert final.status is RunStatus.COMPLETED, final
        assert captured, "模型未被调用"
        sections = _knowledge_sections(captured[0].context)
        assert sections, "KNOWLEDGE 段缺失"
        assert "皮影戏起源于汉代，兴于唐宋。" in sections[0]["text"]
        assert sections[0]["provenance"]["evidence"] == ("h-1",)

    def test_retriever_failure_on_persistent_path_fails_run_safely(
        self, comps, user_id, cleanup,
    ):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(ThreadMetadata(thread_id=tid, user_id=user_id))
        model = FakeModel([
            ModelResponse(content="不应到达", done=True, token_usage=1),
        ])
        harness = _harness(
            comps, model, knowledge_retrieval=BoomKnowledgeRetrieval(),
        )
        run_id, final = _drive(harness, tid, user_id)
        cleanup["runs"].append(run_id)
        assert final.status is RunStatus.FAILED
        assert final.error_code is ErrorCode.KNOWLEDGE_DEGRADED
        assert final.error_message == "知识检索不可用，运行已安全终止"
        assert model.steps_taken == 0
        messages = comps.transcript_store.list_messages(tid)
        assert all(
            str(m.role.value).lower() != "assistant" for m in messages
        )

    def test_qa_profile_persistent_run_narrows_tools(
        self, comps, user_id, cleanup,
    ):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(ThreadMetadata(thread_id=tid, user_id=user_id))
        captured = []
        model = FakeModel(
            [ModelResponse(content="完成", done=True, token_usage=1)],
            on_step=lambda r: captured.append(r),
        )
        harness = _harness(
            comps, model, knowledge_retrieval=_corpus_retriever(),
            profile_policy=heritage_qa_policy(),
        )
        run_id, final = _drive(harness, tid, user_id)
        cleanup["runs"].append(run_id)
        assert final.status is RunStatus.COMPLETED, final
        assert captured[0].allowed_tools == ()
        assert _knowledge_sections(captured[0].context)


class TestCanonicalCompositionRejectsTestStubs:
    """B07-C5.1：canonical 生产组合根拒绝测试检索替身（fail-closed）。

    用 ``env={}``（故意缺 DB 配置）证明校验先于 persistence 配置读取：
    传入替身时得到知识检索拒绝错误而非 DB 配置错误——拒绝发生在建立
    任何 MySQL 连接之前，零持久化副作用。
    """

    def _call(self, *, knowledge_retrieval=None):
        return build_canonical_persistent_composition(
            env={},
            model=FakeModel([]),
            executor=ToolExecutor([], default_timeout_seconds=10),
            identity_provider=object(),
            knowledge_retrieval=knowledge_retrieval,
        )

    def test_rejects_in_memory_substring_stub(self):
        """子串匹配替身 → 拒绝，错误来自知识检索门而非 DB 配置缺失。"""
        with pytest.raises(ValueError, match="生产级语义嵌入") as exc_info:
            self._call(knowledge_retrieval=InMemoryKnowledgeRetrieval())
        assert "AGENT_DB" not in str(exc_info.value)

    def test_rejects_hashing_built_corpus_retriever(self):
        """hashing 替身构造的检索器（结构标记 True、嵌入标记透传 False）
        → 同样拒绝——生产检索的语义性来自其注入的 embedding provider。"""
        with pytest.raises(ValueError, match="生产级语义嵌入"):
            self._call(knowledge_retrieval=_corpus_retriever())

    def test_none_retrieval_passes_gate_then_fails_on_missing_db(self):
        """None（能力缺席语义）通过校验门 → 继续走 persistence fail-closed
        （报 DB 配置缺失，而非知识检索拒绝）——收紧不改变缺席语义。"""
        with pytest.raises(Exception) as exc_info:
            self._call()
        assert "生产级语义嵌入" not in str(exc_info.value)
        assert "AGENT_DB" in str(exc_info.value)


# ── B07-C5.2：真实本地 BGE + 临时 Chroma 的持久化路径 ───────────────────

_BGE_MODEL_DIR = Path(__file__).resolve().parents[2] / "data" / "models" / "bge-small-zh"
requires_bge = pytest.mark.skipif(
    not _BGE_MODEL_DIR.is_dir(), reason=f"本地 bge-small-zh 模型不存在: {_BGE_MODEL_DIR}"
)


@pytest.fixture(scope="module")
def bge_chroma_retriever(tmp_path_factory):
    """真实 BGE + 测试临时目录下的新版 Chroma collection（module 级复用；
    不触碰旧系统 Chroma——tmp 路径经 ChromaVectorIndex 隔离校验）。"""
    provider = LocalBgeEmbeddingProvider(_BGE_MODEL_DIR)
    persist_dir = tmp_path_factory.mktemp("bge-chroma-it")
    index = ChromaVectorIndex(create=True,
        persist_dir=persist_dir, collection="kb_bge_mysql_it"
    )
    chunks = [
        KnowledgeChunk(
            chunk_id="c-py", doc_id="d-py", chunk_index=0,
            content="皮影戏是用兽皮或纸板做成的人物剪影，艺人在白色幕布后面"
                    "操纵影人，配合灯光与唱腔表演民间故事。",
            metadata={"scope": "public", "heritage_id": "h-py",
                      "title": "皮影戏"},
        ),
    ]

    async def seed():
        vectors = await provider.embed_documents([c.content for c in chunks])
        await index.add(chunks, vectors)

    asyncio.run(seed())
    retriever = CorpusKnowledgeRetriever(embedding_provider=provider, index=index)
    yield retriever
    provider.close()


@requires_bge
class TestMySqlBgeKnowledgeBinding:
    """真实 BGE synthetic evidence 经 persistent Harness（真实 MySQL 库）
    进入模型上下文——生产级语义嵌入在持久化路径可用。"""

    def test_bge_chroma_evidence_reaches_model_on_persistent_run(
        self, comps, user_id, cleanup, bge_chroma_retriever,
    ):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(ThreadMetadata(thread_id=tid, user_id=user_id))
        captured = []
        model = FakeModel(
            [ModelResponse(content="已引用知识回答。", done=True, token_usage=1)],
            on_step=lambda r: captured.append(r),
        )
        harness = _harness(
            comps, model, knowledge_retrieval=bge_chroma_retriever,
        )
        run_id, final = _drive(
            harness, tid, user_id, user_input="幕布后面灯光操纵影人表演故事"
        )
        cleanup["runs"].append(run_id)
        assert final.status is RunStatus.COMPLETED, final
        assert captured, "模型未被调用"
        sections = _knowledge_sections(captured[0].context)
        assert sections, "KNOWLEDGE 段缺失"
        assert "皮影戏" in sections[0]["text"]
        assert sections[0]["provenance"]["evidence"] == ("h-py",)


class TestSchemaUnchanged:
    def test_migration_ledger_untouched_and_no_knowledge_tables(self, comps):
        """授权库账本核验：schema_migrations 与代码迁移全集一致（零伪造、
        零缺漏）；库中无 knowledge 字样表（知识索引正文不落库；C5.4 的
        kb_* 语料元数据表为独立批次有意登记，不在本断言口径内）。"""
        from Agent.infrastructure.persistence.schema import MIGRATIONS

        with comps.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT DATABASE()")
                assert cur.fetchone()[0] == "heritage_agent_v1"
                cur.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                )
                versions = [r[0] for r in cur.fetchall()]
                cur.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = DATABASE()"
                )
                tables = {r[0] for r in cur.fetchall()}
        assert versions == [v for v, _ in MIGRATIONS]
        assert not [t for t in tables if "knowledge" in t.lower()]
