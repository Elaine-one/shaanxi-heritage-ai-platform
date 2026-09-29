# -*- coding: utf-8 -*-
"""B07-C5.4：语料版本管理 MySQL 集成测试（v5 ``kb_*`` 表 + 独立 Chroma）。

覆盖（批次验收条件）：
- v5 迁移账本（[1..5] 已应用、幂等重放空、kb_* 三表与关键列存在）；
- ``MySqlKnowledgeCorpusStore`` 真库全行为：corpus upsert（保留
  created_at）、revision 创建/重复主键拒绝、hash 查找（含 exclude_failed）、
  CAS 状态推进（成功/前置不满足拒绝）、发布指针切换与回滚；
- 服务层全链路（真 MySQL store + 真 Chroma 临时目录 per-revision
  collection + 确定性 hashing 替身）：导入 → 校验 → 索引 → ready → 发布
  → 装配检索（evidence provenance 含 corpus/revision/doc/chunk）；
- 索引失败落 failed（真库 CAS 语义），无 ready/无 publication；
- 空库从头升级（临时自测库，前缀 ``heritage_agent_v1_``，测试结束 DROP；
  无建库权限时 skip 如实记录）；
- heritage_db 只读核验：本测试执行前后业务库表数不变（绝不触碰）。

安全边界与既有 MySQL 集成测试一致：精确等于 ``heritage_agent_v1``、
每测试唯一 ID、结束定向 DELETE、绝不 TRUNCATE/DROP/ALTER 主库 schema；
旧系统 Chroma（``Agent/data/chromadb``）不读写（测试索引一律临时目录）。
"""

from __future__ import annotations

import json
import os
import uuid

import pytest

from Agent.infrastructure.persistence import (
    PersistenceConfig,
    SchemaMigrator,
    build_persistence_components,
    load_persistence_config,
)
from Agent.infrastructure.persistence.kb_store import MySqlKnowledgeCorpusStore
from Agent.knowledge.embeddings import HashingEmbeddingProvider
from Agent.knowledge.heritage_source import (
    SOURCE_DATABASE,
    open_read_only_heritage_connection,
)
from Agent.knowledge.ingestion import (
    CorpusIngestionError,
    CorpusIngestionService,
    RevisionStatus,
)
from Agent.knowledge.protocols import RetrievalMode, RetrievalRequest
from Agent.knowledge.vector_index import InMemoryVectorIndex
from Agent.infrastructure.persistence.connection import PersistenceConnectionPool


def _db_env_ready() -> tuple[bool, str]:
    required = [
        "HERITAGE_AGENT_V1_DB_HOST",
        "HERITAGE_AGENT_V1_DB_PORT",
        "HERITAGE_AGENT_V1_DB_NAME",
        "HERITAGE_AGENT_V1_DB_USER",
        "HERITAGE_AGENT_V1_DB_PASSWORD",
        "HERITAGE_AGENT_V1_DB_POOL_SIZE",
    ]
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        return False, "缺少环境变量: " + ", ".join(missing)
    if os.environ["HERITAGE_AGENT_V1_DB_NAME"].strip() != "heritage_agent_v1":
        return False, "HERITAGE_AGENT_V1_DB_NAME 不是授权库名 heritage_agent_v1"
    return True, "ok"


_GATE = _db_env_ready()

requires_mysql = pytest.mark.skipif(
    not _GATE[0], reason=f"MySQL 集成测试前置不满足: {_GATE[1]}"
)

pytestmark = [pytest.mark.asyncio, requires_mysql]


def _heritage_source_env_ready() -> bool:
    return all(
        os.environ.get(key)
        for key in (
            "HERITAGE_CORPUS_RO_DB_HOST",
            "HERITAGE_CORPUS_RO_DB_PORT",
            "HERITAGE_CORPUS_RO_DB_NAME",
            "HERITAGE_CORPUS_RO_DB_USER",
            "HERITAGE_CORPUS_RO_DB_PASSWORD",
        )
    )


requires_heritage_source = pytest.mark.skipif(
    not _heritage_source_env_ready(),
    reason="heritage_db 只读证据需要独立 HERITAGE_CORPUS_RO_DB_* 账号",
)


class ProdMarkerProvider(HashingEmbeddingProvider):
    """装配路径测试替身（显式声明生产标记；仅限本文件，不进生产组合根）。"""

    production_semantic_embedding = True


class BoomIndex:
    """add 必失败的索引替身（模拟索引中途故障）。"""

    async def add(self, chunks, vectors):
        raise RuntimeError("boom")

    async def query(self, vector, top_k):
        return []


class FailReadyOnceStore:
    """真 MySQL store 的故障注入代理：只拒绝最终 ready 提交。

    其余调用均委托给真实 store，用于覆盖“索引已写、最终 CAS 失败后
    仍必须由真实库持久化 failed”的窗口。
    """

    def __init__(self, delegate: MySqlKnowledgeCorpusStore) -> None:
        self._delegate = delegate

    def __getattr__(self, name):
        return getattr(self._delegate, name)

    def transition_status(self, revision_id, expected, to, **kwargs):
        if expected == "indexing" and to == "ready":
            raise RuntimeError("simulated final ready CAS failure")
        return self._delegate.transition_status(revision_id, expected, to, **kwargs)


def _doc(**overrides) -> dict:
    base = {
        "doc_id": "piying-001",
        "title": "皮影戏概述",
        "content": "影人" * 300,
        "scope": "public",
        "language": "zh",
        "source": "合成样例语料（测试专用，非真实非遗内容）",
        "license": "CC0",
        "metadata": {"heritage_id": "IV-1"},
    }
    base.update(overrides)
    return base


def _manifest(*docs: dict) -> bytes:
    return ("\n".join(json.dumps(d, ensure_ascii=False) for d in docs) + "\n").encode(
        "utf-8"
    )


@pytest.fixture(scope="module")
def comps():
    components = build_persistence_components(load_persistence_config())
    assert components.pool.database == "heritage_agent_v1"
    with components.pool.transaction() as cur:
        cur.execute("SELECT DATABASE()")
        row = cur.fetchone()
        assert row is not None and row[0] == "heritage_agent_v1", (
            f"连接数据库 {row[0] if row else None!r} 不是授权库 heritage_agent_v1"
        )
    yield components
    components.close()


@pytest.fixture
def corpus_prefix():
    return f"itkb-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def cleanup(comps, corpus_prefix):
    """定向清理：删除本测试前缀的 kb_* 行；绝不 TRUNCATE/DROP/ALTER。"""
    yield corpus_prefix
    with comps.pool.transaction() as cur:
        cur.execute(
            "DELETE FROM kb_revisions WHERE corpus_id LIKE %s", (corpus_prefix + "%",)
        )
        cur.execute(
            "DELETE FROM kb_publications WHERE corpus_id LIKE %s",
            (corpus_prefix + "%",),
        )
        cur.execute(
            "DELETE FROM kb_corpora WHERE corpus_id LIKE %s", (corpus_prefix + "%",)
        )

# ── 迁移账本与幂等 ────────────────────────────────────────────────────────


class TestV5Migration:
    def test_v5_ledger_and_tables_present(self, comps):
        applied = SchemaMigrator(comps.pool).applied_versions()
        for version in (1, 2, 3, 4, 5):
            assert version in applied, f"迁移版本 {version} 未落账"
        with comps.pool.transaction() as cur:
            cur.execute(
                "SELECT TABLE_NAME FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN "
                "('kb_corpora', 'kb_revisions', 'kb_publications')"
            )
            tables = {row[0] for row in cur.fetchall()}
        assert tables == {"kb_corpora", "kb_revisions", "kb_publications"}

    def test_apply_pending_idempotent(self, comps):
        assert SchemaMigrator(comps.pool).apply_pending() == []

    def test_kb_revisions_unique_collection_constraint(self, comps):
        """collection_name 全库唯一约束存在（防混写的 DB 兜底）。"""
        with comps.pool.transaction() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.STATISTICS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'kb_revisions' "
                "AND INDEX_NAME = 'uq_kb_revision_collection' AND NON_UNIQUE = 0"
            )
            row = cur.fetchone()
        assert row is not None and int(row[0]) == 1


# ── MySqlKnowledgeCorpusStore 真库行为 ────────────────────────────────────


class TestMySqlStore:
    def test_corpus_upsert_preserves_created_at(self, comps, cleanup):
        store = MySqlKnowledgeCorpusStore(comps.pool)
        corpus_id = cleanup
        store.upsert_corpus(corpus_id, "初版标题", None, "2026-01-01T00:00:00+00:00")
        first = store.get_corpus(corpus_id)
        assert first is not None and first.title == "初版标题"
        store.upsert_corpus(corpus_id, "改版标题", "描述", "2026-01-02T00:00:00+00:00")
        second = store.get_corpus(corpus_id)
        assert second.title == "改版标题"
        assert second.created_at == first.created_at  # created_at 保留
        assert second.updated_at == "2026-01-02T00:00:00+00:00"

    def test_revision_create_and_duplicate_rejected(self, comps, cleanup):
        from Agent.knowledge.ingestion import RevisionRecord

        store = MySqlKnowledgeCorpusStore(comps.pool)
        record = RevisionRecord(
            revision_id=uuid.uuid4().hex,
            corpus_id=cleanup,
            status="draft",
            source_manifest_hash="a" * 64,
            document_count=None,
            chunk_count=None,
            collection_name=f"kb-{uuid.uuid4().hex}",
            error_summary=None,
            created_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:00+00:00",
        )
        store.create_revision(record)
        with pytest.raises(CorpusIngestionError):
            store.create_revision(record)  # 重复主键拒绝覆盖
        fetched = store.get_revision(record.revision_id)
        assert fetched is not None
        assert fetched.corpus_id == cleanup
        assert fetched.status == "draft"
        assert fetched.source_manifest_hash == "a" * 64

    def test_find_by_hash_with_exclude_failed(self, comps, cleanup):
        from Agent.knowledge.ingestion import RevisionRecord

        store = MySqlKnowledgeCorpusStore(comps.pool)
        common_hash = "b" * 64
        failed = RevisionRecord(
            revision_id=uuid.uuid4().hex,
            corpus_id=cleanup,
            status="failed",
            source_manifest_hash=common_hash,
            document_count=1,
            chunk_count=1,
            collection_name=f"kb-{uuid.uuid4().hex}",
            error_summary="历史失败",
            created_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:00+00:00",
        )
        store.create_revision(failed)
        assert (
            store.find_revision_by_hash(cleanup, common_hash, exclude_failed=True)
            is None
        )
        found = store.find_revision_by_hash(cleanup, common_hash, exclude_failed=False)
        assert found is not None and found.revision_id == failed.revision_id

    def test_cas_transition_success_and_conflict(self, comps, cleanup):
        from Agent.knowledge.ingestion import RevisionRecord

        store = MySqlKnowledgeCorpusStore(comps.pool)
        record = RevisionRecord(
            revision_id=uuid.uuid4().hex,
            corpus_id=cleanup,
            status="draft",
            source_manifest_hash="c" * 64,
            document_count=None,
            chunk_count=None,
            collection_name=f"kb-{uuid.uuid4().hex}",
            error_summary=None,
            created_at="2026-01-01T00:00:00+00:00",
            updated_at="2026-01-01T00:00:00+00:00",
        )
        store.create_revision(record)
        updated = store.transition_status(
            record.revision_id,
            "draft",
            "validated",
            document_count=2,
            chunk_count=3,
        )
        assert updated.status == "validated"
        assert updated.document_count == 2 and updated.chunk_count == 3
        with pytest.raises(CorpusIngestionError):  # 前置状态不满足 → 稳定拒绝
            store.transition_status(record.revision_id, "draft", "indexing")

    def test_publication_pointer_switch_and_rollback(self, comps, cleanup):
        from Agent.knowledge.ingestion import RevisionRecord

        store = MySqlKnowledgeCorpusStore(comps.pool)
        rev_a = uuid.uuid4().hex
        rev_b = uuid.uuid4().hex
        for rev in (rev_a, rev_b):
            store.create_revision(
                RevisionRecord(
                    revision_id=rev,
                    corpus_id=cleanup,
                    status="ready",
                    source_manifest_hash="d" * 64,
                    document_count=1,
                    chunk_count=1,
                    collection_name=f"kb-{rev}",
                    error_summary=None,
                    created_at="2026-01-01T00:00:00+00:00",
                    updated_at="2026-01-01T00:00:00+00:00",
                )
            )
        assert store.get_publication(cleanup) is None
        store.publish(cleanup, rev_a, "t1")
        assert store.get_publication(cleanup).active_revision_id == rev_a
        store.publish(cleanup, rev_b, "t2")
        assert store.get_publication(cleanup).active_revision_id == rev_b
        store.publish(cleanup, rev_a, "t3")  # 回滚 = 指针切回
        assert store.get_publication(cleanup).active_revision_id == rev_a
        # 指针切换不改写 revision 行
        assert store.get_revision(rev_a).status == "ready"
        assert store.get_revision(rev_b).status == "ready"

    def test_unpublish_cas_delete_and_mismatch_rejected(self, comps, cleanup):
        """B07-C17：下架 = CAS 条件删除（corpus_id + expected 双钉住）。"""
        from Agent.knowledge.ingestion import RevisionRecord

        store = MySqlKnowledgeCorpusStore(comps.pool)
        rev_a = uuid.uuid4().hex
        rev_b = uuid.uuid4().hex
        for rev in (rev_a, rev_b):
            store.create_revision(
                RevisionRecord(
                    revision_id=rev,
                    corpus_id=cleanup,
                    status="ready",
                    source_manifest_hash="e" * 64,
                    document_count=1,
                    chunk_count=1,
                    collection_name=f"kb-{rev}",
                    error_summary=None,
                    created_at="2026-01-01T00:00:00+00:00",
                    updated_at="2026-01-01T00:00:00+00:00",
                )
            )
        store.publish(cleanup, rev_a, "t1")
        store.publish(cleanup, rev_b, "t2")
        # expected 不匹配（指针已被并发切到 rev_b）→ 拒绝，指针不动
        with pytest.raises(CorpusIngestionError):
            store.unpublish(cleanup, rev_a)
        assert store.get_publication(cleanup).active_revision_id == rev_b
        # expected 匹配 → 删除指针；revision 行不动
        store.unpublish(cleanup, rev_b)
        assert store.get_publication(cleanup) is None
        assert store.get_revision(rev_b).status == "ready"
        # 指针已不存在 → 同一固定文案拒绝（不区分两种情形）
        with pytest.raises(CorpusIngestionError):
            store.unpublish(cleanup, rev_b)


# ── 服务层全链路（真 MySQL + 真 Chroma 临时目录） ─────────────────────────


class TestServicePipelineOnRealBacking:
    async def test_full_flow_publish_and_retrieve(
        self, comps, cleanup, tmp_path
    ):
        store = MySqlKnowledgeCorpusStore(comps.pool)
        indexes: dict[str, object] = {}

        def index_factory(revision_id: str):
            from Agent.knowledge.chroma_index import ChromaVectorIndex

            return ChromaVectorIndex(
                persist_dir=tmp_path / revision_id,
                collection=f"kb-{revision_id}",
            )

        service = CorpusIngestionService(store=store, index_factory=index_factory)
        raw = _manifest(_doc(), _doc(doc_id="nianhua-001", content="x" * 500))
        revision = service.create_revision(
            corpus_id=cleanup, raw_manifest=raw, corpus_title="合成语料"
        )
        assert revision.status == RevisionStatus.DRAFT.value
        service.validate_revision(revision.revision_id, raw_manifest=raw)
        ready = await service.index_revision(
            revision.revision_id,
            raw_manifest=raw,
            embedding_provider=HashingEmbeddingProvider(),
        )
        assert ready.status == RevisionStatus.READY.value
        assert ready.chunk_count == 3
        service.publish_revision(cleanup, revision.revision_id)

        retriever = service.assemble_published_retrieval(
            cleanup, embedding_provider=ProdMarkerProvider()
        )
        assert retriever is not None
        assert retriever.revision_id == revision.revision_id
        result = await retriever.retrieve(
            RetrievalRequest(query="影人", mode=RetrievalMode.VECTOR, top_k=3)
        )
        assert result.evidence
        provenance = result.evidence[0].provenance
        assert provenance["corpus_id"] == cleanup
        assert provenance["revision_id"] == revision.revision_id
        assert provenance["doc_id"] == "piying-001"
        assert provenance["chunk_id"].startswith("piying-001::c")
        assert provenance["scope"] == "public"
        # 独立 collection 名可追溯（kb-<revision_id>）
        assert ready.collection_name == f"kb-{revision.revision_id}"

    async def test_index_failure_marks_failed_no_publication(
        self, comps, cleanup, tmp_path
    ):
        store = MySqlKnowledgeCorpusStore(comps.pool)
        service = CorpusIngestionService(
            store=store, index_factory=lambda rid: BoomIndex()
        )
        raw = _manifest(_doc())
        revision = service.create_revision(
            corpus_id=cleanup, raw_manifest=raw, corpus_title="合成语料"
        )
        service.validate_revision(revision.revision_id, raw_manifest=raw)
        with pytest.raises(CorpusIngestionError):
            await service.index_revision(
                revision.revision_id,
                raw_manifest=raw,
                embedding_provider=HashingEmbeddingProvider(),
            )
        after = store.get_revision(revision.revision_id)
        assert after.status == "failed"
        assert after.error_summary
        assert store.get_publication(cleanup) is None
        # 失败后同清单重试 → 新 revision（失败不可复活）
        retry = service.create_revision(
            corpus_id=cleanup, raw_manifest=raw, corpus_title="合成语料"
        )
        assert retry.revision_id != revision.revision_id

    async def test_ready_commit_failure_persists_failed_in_mysql(
        self, comps, cleanup
    ):
        """索引成功、最终 ready CAS 失败时，真 MySQL 必须记录 failed。"""
        backing_store = MySqlKnowledgeCorpusStore(comps.pool)
        store = FailReadyOnceStore(backing_store)
        index = InMemoryVectorIndex()
        service = CorpusIngestionService(
            store=store, index_factory=lambda rid: index
        )
        raw = _manifest(_doc())
        revision = service.create_revision(
            corpus_id=cleanup, raw_manifest=raw, corpus_title="合成语料"
        )
        service.validate_revision(revision.revision_id, raw_manifest=raw)

        with pytest.raises(CorpusIngestionError, match="已落 failed"):
            await service.index_revision(
                revision.revision_id,
                raw_manifest=raw,
                embedding_provider=HashingEmbeddingProvider(),
            )

        after = backing_store.get_revision(revision.revision_id)
        assert after is not None and after.status == RevisionStatus.FAILED.value
        assert after.error_summary == "知识索引或最终状态提交失败，revision 已落 failed"
        assert backing_store.get_publication(cleanup) is None
        assert index._entries


# ── 空库从头升级（临时自测库） ─────────────────────────────────────────────


class TestEmptyDatabaseUpgrade:
    def test_fresh_database_applies_full_chain(self, comps):
        """空库从头应用当前完整迁移链（临时自测库；无权限时 skip）。"""
        import pymysql
        from Agent.infrastructure.persistence.schema import MIGRATIONS

        config = load_persistence_config()
        scratch_name = f"heritage_agent_v1_v6check_{uuid.uuid4().hex[:10]}"
        admin = pymysql.connect(
            host=config.host,
            port=config.port,
            user=config.user,
            password=config.password,
            charset="utf8mb4",
        )
        created = False
        try:
            with admin.cursor() as cur:
                try:
                    cur.execute(f"CREATE DATABASE {scratch_name} CHARACTER SET utf8mb4")
                    created = True
                except pymysql.err.OperationalError as exc:
                    pytest.skip(f"测试账号无建库权限，空库升级用例跳过: {exc}")
            admin.commit()
            scratch_config = PersistenceConfig(
                host=config.host,
                port=config.port,
                database=scratch_name,
                user=config.user,
                password=config.password,
                pool_size=2,
            )
            pool = PersistenceConnectionPool(scratch_config)
            try:
                applied = SchemaMigrator(pool).apply_pending()
                assert applied == list(range(1, len(MIGRATIONS) + 1))  # 空库一次到位
                assert SchemaMigrator(pool).apply_pending() == []  # 幂等重放
                with pool.transaction() as cur:
                    cur.execute(
                        "SELECT TABLE_NAME FROM information_schema.TABLES "
                        "WHERE TABLE_SCHEMA = DATABASE() ORDER BY TABLE_NAME"
                    )
                    tables = {row[0] for row in cur.fetchall()}
                assert {
                    "kb_corpora",
                    "kb_revisions",
                    "kb_publications",
                    "planning_drafts",
                    "threads",
                    "runs",
                } <= tables
            finally:
                pool.close()
        finally:
            if created:
                with admin.cursor() as cur:
                    cur.execute(f"DROP DATABASE {scratch_name}")
                admin.commit()
            admin.close()

    def test_existing_v1_to_v4_database_applies_pending_chain(self, comps, monkeypatch):
        """已运行旧迁移链 v1..v4 的库升级时，只追加 pending 版本（v5..v9）。

        这是与空库全链路不同的升级状态：先以同一个正式迁移器建立真实
        v1..v4 历史账本和表，再恢复完整迁移集合，验证 v5..v9 是唯一 pending
        版本，且不重放/改写既有版本。
        """
        import pymysql
        from Agent.infrastructure.persistence import schema as schema_module

        config = load_persistence_config()
        scratch_name = f"heritage_agent_v1_v4upgrade_{uuid.uuid4().hex[:10]}"
        admin = pymysql.connect(
            host=config.host,
            port=config.port,
            user=config.user,
            password=config.password,
            charset="utf8mb4",
        )
        created = False
        try:
            with admin.cursor() as cur:
                try:
                    cur.execute(f"CREATE DATABASE {scratch_name} CHARACTER SET utf8mb4")
                    created = True
                except pymysql.err.OperationalError as exc:
                    pytest.skip(f"测试账号无建库权限，v1-v4 升级用例跳过: {exc}")
            admin.commit()
            scratch_config = PersistenceConfig(
                host=config.host,
                port=config.port,
                database=scratch_name,
                user=config.user,
                password=config.password,
                pool_size=2,
            )
            pool = PersistenceConnectionPool(scratch_config)
            try:
                complete_chain = list(schema_module.MIGRATIONS)
                monkeypatch.setattr(schema_module, "MIGRATIONS", complete_chain[:4])
                legacy_migrator = SchemaMigrator(pool)
                assert legacy_migrator.apply_pending() == [1, 2, 3, 4]
                assert legacy_migrator.applied_versions() == [1, 2, 3, 4]

                monkeypatch.setattr(schema_module, "MIGRATIONS", complete_chain)
                upgraded = SchemaMigrator(pool)
                pending_versions = [version for version, _ in complete_chain[4:]]
                assert upgraded.pending() == pending_versions
                assert upgraded.apply_pending() == pending_versions
                assert upgraded.applied_versions() == [
                    version for version, _ in complete_chain]
                assert upgraded.apply_pending() == []
                with pool.transaction() as cur:
                    cur.execute(
                        "SELECT TABLE_NAME FROM information_schema.TABLES "
                        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN "
                        "('kb_corpora', 'kb_revisions', 'kb_publications')"
                    )
                    tables = {row[0] for row in cur.fetchall()}
                assert tables == {"kb_corpora", "kb_revisions", "kb_publications"}
            finally:
                pool.close()
        finally:
            if created:
                with admin.cursor() as cur:
                    cur.execute(f"DROP DATABASE {scratch_name}")
                admin.commit()
            admin.close()

    def test_v8_guard_skips_preexisting_column(self, comps):
        """B07-C14 R17（guard 分支）：账本未记 v8 而 artifacts.content
        列已存在的旧库（模拟一次性人工对齐补列）→ guard 跳过重复加列、
        仍如实落账 v8。在临时自测库演练，不触碰授权库；guard 失效时
        ALTER 会抛 duplicate column 异常使本用例变红。"""
        import pymysql
        from Agent.infrastructure.persistence.schema import MIGRATIONS

        config = load_persistence_config()
        scratch_name = f"heritage_agent_v1_v8guard_{uuid.uuid4().hex[:10]}"
        admin = pymysql.connect(
            host=config.host,
            port=config.port,
            user=config.user,
            password=config.password,
            charset="utf8mb4",
        )
        created = False
        try:
            with admin.cursor() as cur:
                try:
                    cur.execute(f"CREATE DATABASE {scratch_name} CHARACTER SET utf8mb4")
                    created = True
                except pymysql.err.OperationalError as exc:
                    pytest.skip(f"测试账号无建库权限，v8 guard 用例跳过: {exc}")
            admin.commit()
            scratch_config = PersistenceConfig(
                host=config.host,
                port=config.port,
                database=scratch_name,
                user=config.user,
                password=config.password,
                pool_size=2,
            )
            pool = PersistenceConnectionPool(scratch_config)
            try:
                migrator = SchemaMigrator(pool)
                assert migrator.apply_pending() == list(
                    range(1, len(MIGRATIONS) + 1))
                # 模拟"人工补列旧库"：列已在（全链建好）而账本回退到 v7。
                with pool.transaction() as cur:
                    cur.execute(
                        "DELETE FROM schema_migrations WHERE version = 8"
                    )
                assert migrator.pending() == [8]
                # guard 命中：跳过 ALTER、仍落账；失效则此处抛
                # duplicate column（1060）。
                assert migrator.apply_pending() == [8]
                assert migrator.applied_versions() == [
                    version for version, _ in MIGRATIONS]
                assert migrator.apply_pending() == []  # 幂等重放
                with pool.transaction() as cur:
                    cur.execute(
                        "SELECT COUNT(*) FROM information_schema.COLUMNS "
                        "WHERE TABLE_SCHEMA = DATABASE() "
                        "AND TABLE_NAME = 'artifacts' "
                        "AND COLUMN_NAME = 'content'"
                    )
                    assert cur.fetchone()[0] == 1
            finally:
                pool.close()
        finally:
            if created:
                with admin.cursor() as cur:
                    cur.execute(f"DROP DATABASE {scratch_name}")
                admin.commit()
            admin.close()


# ── heritage_db 只读核验 ──────────────────────────────────────────────────


class TestBusinessDbUntouched:
    @requires_heritage_source
    def test_heritage_db_table_count_unchanged(self, comps, cleanup):
        """本测试执行前后业务库 heritage_db 表数不变（只读核验）。"""
        store = MySqlKnowledgeCorpusStore(comps.pool)
        def business_table_count() -> int:
            conn = open_read_only_heritage_connection(
                host=os.environ["HERITAGE_CORPUS_RO_DB_HOST"],
                port=int(os.environ["HERITAGE_CORPUS_RO_DB_PORT"]),
                user=os.environ["HERITAGE_CORPUS_RO_DB_USER"],
                password=os.environ["HERITAGE_CORPUS_RO_DB_PASSWORD"],
                database=os.environ["HERITAGE_CORPUS_RO_DB_NAME"],
            )
            try:
                with conn.cursor() as cursor:
                    cursor.execute(
                        "SELECT COUNT(*) FROM information_schema.TABLES "
                        "WHERE TABLE_SCHEMA = %s",
                        (SOURCE_DATABASE,),
                    )
                    return cursor.fetchone()[0]
            finally:
                conn.close()

        biz_before = business_table_count()
        corpus_id = cleanup
        store.upsert_corpus(corpus_id, "t", None, "now")
        store.get_corpus(corpus_id)
        biz_after = business_table_count()
        assert biz_before == biz_after
