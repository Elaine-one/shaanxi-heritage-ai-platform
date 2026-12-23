# -*- coding: utf-8 -*-
"""heritage_db 只读语料源契约测试（allow-list/边界/预览/合成 e2e）。

固化事实（批次验收条件）：

- allow-list 边界：MySQL 抽取路径仅执行显式列清单 SELECT（无 ``*``、
 表名唯一且为登记表）、information_schema 列查询**参数化**；连接默认
 库与 session 只读标志不满足即 fail-closed 拒绝；数据库异常包装为固定
 文案（不泄漏 SQL/连接信息/错误原文）；列核对缺列/出现保留发布状态列
 即拒绝；
- 映射边界：空正文/缺失名称/超长正文/非法编码（代理对）/主键缺失/重复
 identity 逐一拒绝（原因封闭枚举，只报主键与原因，不报原文）；HTML
 实体与标签确定性清洗并计数；控制字符剔除；换行归一；图片 URL 不进
 正文与清单字节（仅计数）；缺失类别进聚合（"(未填写)"），不拒绝；
- 候选模型：frozen + provenance 递归冻结 + JSON 安全
 （``unfreeze_json`` 后可序列化）；
- 预览纯函数与确定：同合成行集重复预览 manifest hash/字节数/chunk 数/
 聚合统计逐位一致（与抽取时间无关）；占位许可口径 ``manifest_bytes``
 为 ``None``（fail-closed），确认许可后字节可产出且经 C5.4
 ``preview_manifest`` 对齐；许可门空白/超长拒绝；
- 合成端到端（零真实库、零正式索引）：业务行 → 候选 manifest → C5.4
 预检 → 内存索引 → 发布 → 检索 evidence 回指 heritage_id 与
 provenance（corpus/revision/source/heritage_id）；scope fail-closed；
- 版本与失效语义（合成）：更新/删除 → 新 manifest hash → 新 revision
 （不覆盖旧 revision）；发布指针切换后被删条目退出检索；同 hash 重放
 幂等不新建。

全部使用内存替身，不触碰旧系统 Chroma、不访问 MySQL/网络（真实库只读
integration 检查见 tests/integration/test_mysql_heritage_source.py）。
"""

from __future__ import annotations

import hashlib
import json

import pytest

from Agent.core.contracts.protocols import unfreeze_json
from Agent.knowledge.indexes.embeddings import HashingEmbeddingProvider
from Agent.knowledge.ingestion.heritage_source import (
    HERITAGE_CORPUS_LANGUAGE,
    HERITAGE_CORPUS_SCOPE,
    HERITAGE_LICENSE_PLACEHOLDER,
    HERITAGE_MAPPING_VERSION,
    HERITAGE_SELECT_COLUMNS,
    REJECT_CONTENT_TOO_LONG,
    REJECT_DUPLICATE_IDENTITY,
    REJECT_EMPTY_CONTENT,
    REJECT_INVALID_ENCODING,
    REJECT_MISSING_IDENTITY,
    REJECT_MISSING_NAME,
    SOURCE_DATABASE,
    SOURCE_TABLE,
    HeritageCandidateDocument,
    HeritageSourceError,
    MySqlHeritageCorpusSource,
    build_heritage_corpus_preview,
    build_heritage_extraction,
    validate_registered_columns,
)
from Agent.knowledge.ingestion.ingest import MAX_CONTENT_CHARS, preview_manifest
from Agent.knowledge.ingestion.ingestion import (
    CorpusIngestionService,
    InMemoryCorpusRevisionStore,
    RevisionStatus,
)
from Agent.knowledge.protocols import RetrievalMode, RetrievalRequest
from Agent.knowledge.indexes.vector_index import InMemoryVectorIndex

pytestmark = pytest.mark.asyncio

# 合成样例行（公开资料形态；与真实业务内容无关）
def _row(pk=1, **overrides) -> dict:
    base = {
        "id": pk,
        "name": f"测试非遗项目{pk}",
        "level": "国家级",
        "category": "传统技艺",
        "region": "陕西西安",
        "batch": "第五批",
        "description": f"<p>项目{pk}的简介，含 &amp; 实体。</p>",
        "history": "历史渊源文本。",
        "features": "",
        "value": None,
        "status": "存续状况良好。",
        "protection_measures": None,
        "inheritors": "传承人甲",
        "related_works": None,
        "main_image_url": f"http://img.example/{pk}.jpg",
        "gallery_image_urls": json.dumps([f"u{pk}-1", f"u{pk}-2"]),
    }
    base.update(overrides)
    return base


# ---- allow-list 与 MySQL 路径（FakeConnection；不触真实库） ----------------


class _Outcome:
    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class FakeCursor:
    def __init__(self, conn) -> None:
        self._conn = conn

    def execute(self, sql, args=None):
        self._conn.executed.append((sql, args))
        if self._conn.fail_on and self._conn.fail_on in sql:
            raise self._conn.error
        self._current = self._conn.queue.pop(0)

    def fetchone(self):
        return self._current.fetchone()

    def fetchall(self):
        return self._current.fetchall()

    def close(self):
        pass


class FakeConnection:
    """按序回放查询结果的连接替身（记录全部 SQL 与参数供断言）。"""

    def __init__(self, queue, *, fail_on=None, error=None) -> None:
        self.queue = list(queue)
        self.executed = []
        self.closed = False
        self.fail_on = fail_on
        self.error = error

    def cursor(self):
        return FakeCursor(self)

    def close(self):
        self.closed = True


def _fake_conn(columns=None, rows=None) -> FakeConnection:
    return FakeConnection(
        [
            _Outcome([("heritage_db",)]),
            _Outcome([(1,)]),
            _Outcome([(c,) for c in (columns or HERITAGE_SELECT_COLUMNS)]),
            _Outcome(rows or []),
        ]
    )


def _select_sql(conn: FakeConnection) -> str:
    selects = [sql for sql, _ in conn.executed if sql.upper().startswith("SELECT ID")]
    assert len(selects) == 1
    return selects[0]


class TestAllowListBoundary:
    async def test_select_is_explicit_column_list_without_star(self):
        conn = _fake_conn(rows=[tuple(range(len(HERITAGE_SELECT_COLUMNS)))])
        source = MySqlHeritageCorpusSource(lambda: conn)
        extraction = source.extract()
        sql = _select_sql(conn)
        assert "*" not in sql
        assert f"FROM {SOURCE_TABLE}" in sql
        for column in HERITAGE_SELECT_COLUMNS:
            assert column in sql
        assert extraction.row_count == 1

    async def test_information_schema_query_is_parameterized(self):
        conn = _fake_conn()
        MySqlHeritageCorpusSource(lambda: conn).extract()
        info_queries = [
            (sql, args)
            for sql, args in conn.executed
            if "information_schema" in sql
        ]
        assert len(info_queries) == 1
        assert info_queries[0][1] == (SOURCE_DATABASE, SOURCE_TABLE)

    async def test_only_registered_table_is_referenced(self):
        conn = _fake_conn()
        MySqlHeritageCorpusSource(lambda: conn).extract()
        for sql, _ in conn.executed:
            # 带 FROM 的查询只允许引用登记源表（information_schema 除外）
            if "from" in sql.lower():
                assert (
                    f"from {SOURCE_TABLE}" in sql.lower()
                    or "information_schema" in sql.lower()
                )
            # 用户/会话/收藏/日志等敏感表在任何 SQL 中不可出现
            for banned in (
                "auth_user", "django_session", "favorite",
                "forum", "news", "policy", "token",
            ):
                assert banned not in sql.lower()

    async def test_wrong_database_fails_closed(self):
        conn = FakeConnection(
            [_Outcome([("heritage_agent_v1",)]), _Outcome([(1,)])]
        )
        with pytest.raises(HeritageSourceError) as exc_info:
            MySqlHeritageCorpusSource(lambda: conn).extract()
        assert "拒绝抽取" in str(exc_info.value)
        assert conn.closed

    async def test_session_not_read_only_fails_closed(self):
        conn = FakeConnection([_Outcome([("heritage_db",)]), _Outcome([(0,)])])
        with pytest.raises(HeritageSourceError):
            MySqlHeritageCorpusSource(lambda: conn).extract()
        assert conn.closed

    async def test_missing_registered_column_fails_closed(self):
        columns = [c for c in HERITAGE_SELECT_COLUMNS if c != "description"]
        conn = _fake_conn(columns=columns)
        with pytest.raises(HeritageSourceError) as exc_info:
            MySqlHeritageCorpusSource(lambda: conn).extract()
        assert "缺少已登记列" in str(exc_info.value)
        # 拒绝前仍只执行了登记列清单 SELECT（无 SELECT *）
        assert "*" not in _select_sql(conn)

    async def test_reserved_publish_status_column_fails_closed(self):
        conn = _fake_conn(columns=[*HERITAGE_SELECT_COLUMNS, "is_published"])
        with pytest.raises(HeritageSourceError) as exc_info:
            MySqlHeritageCorpusSource(lambda: conn).extract()
        assert "发布状态列" in str(exc_info.value)

    async def test_db_error_is_wrapped_without_internals(self):
        class FakeDbError(Exception):
            pass

        conn = FakeConnection(
            [_Outcome([("heritage_db",)]), _Outcome([(1,)])],
            fail_on="information_schema",
            error=FakeDbError("secret: mysql://user:pass@host/db"),
        )
        with pytest.raises(HeritageSourceError) as exc_info:
            MySqlHeritageCorpusSource(lambda: conn).extract()
        message = str(exc_info.value)
        assert "只读抽取失败" in message
        assert "pass" not in message
        assert "mysql://" not in message
        assert exc_info.value.error_kind == "FakeDbError"

    async def test_connection_factory_failure_is_wrapped(self):
        def broken_factory():
            raise RuntimeError("creds leaked here")

        with pytest.raises(HeritageSourceError) as exc_info:
            MySqlHeritageCorpusSource(broken_factory).extract()
        assert "只读连接失败" in str(exc_info.value)
        assert "creds" not in str(exc_info.value)


class TestColumnValidation:
    def test_exact_set_passes(self):
        validate_registered_columns(set(HERITAGE_SELECT_COLUMNS))

    def test_missing_column_rejected(self):
        with pytest.raises(HeritageSourceError):
            validate_registered_columns({"id", "name"})

    def test_reserved_column_rejected(self):
        with pytest.raises(HeritageSourceError):
            validate_registered_columns({*HERITAGE_SELECT_COLUMNS, "is_deleted"})


# ---- 映射边界（纯函数；合成行） --------------------------------------------


class TestMappingBoundaries:
    def test_valid_row_composes_document(self):
        extraction = build_heritage_extraction([_row(7)])
        assert extraction.rejections == ()
        doc = extraction.candidates[0]
        assert doc.doc_id == "heritage-7"
        assert doc.heritage_id == "heritage-7"
        assert doc.title == "测试非遗项目7"
        # 富文本清洗：标签剥离、实体反转义
        assert doc.content.startswith("《测试非遗项目7》\n")
        assert "级别：国家级" in doc.content
        assert "<p>" not in doc.content and "&amp;" not in doc.content
        assert "项目7的简介，含 & 实体。" in doc.content
        assert "【历史渊源】历史渊源文本。" in doc.content
        assert "【传承人】传承人甲" in doc.content
        # 空小节不出现在正文
        assert "【基本内容与特征】" not in doc.content
        assert "【重要价值】" not in doc.content
        # provenance 事实
        assert doc.provenance["source_table"] == SOURCE_TABLE
        assert doc.provenance["source_pk"] == 7
        assert doc.provenance["mapping_version"] == HERITAGE_MAPPING_VERSION
        assert doc.scope == HERITAGE_CORPUS_SCOPE
        assert doc.language == HERITAGE_CORPUS_LANGUAGE

    def test_empty_description_rejected(self):
        extraction = build_heritage_extraction([_row(1, description="   ")])
        assert extraction.candidates == ()
        assert extraction.rejections[0].reason == REJECT_EMPTY_CONTENT
        assert extraction.rejections[0].source_pk == 1

    def test_missing_name_rejected(self):
        extraction = build_heritage_extraction([_row(2, name=None)])
        assert extraction.rejections[0].reason == REJECT_MISSING_NAME

    def test_content_too_long_rejected_not_truncated(self):
        extraction = build_heritage_extraction(
            [_row(3, description="长" * (MAX_CONTENT_CHARS + 10))]
        )
        assert extraction.rejections[0].reason == REJECT_CONTENT_TOO_LONG
        assert extraction.candidates == ()

    def test_surrogate_encoding_rejects_whole_row(self):
        extraction = build_heritage_extraction([_row(4, history="坏\ud800值")])
        assert extraction.rejections[0].reason == REJECT_INVALID_ENCODING
        # 非法编码行不可信，不参与聚合
        assert extraction.stats.counted_rows == 0

    def test_control_chars_stripped_and_newline_normalized(self):
        extraction = build_heritage_extraction(
            [_row(5, description="正文\x00\x1f清洗\r\n两行")]
        )
        content = extraction.candidates[0].content
        assert "\x00" not in content and "\x1f" not in content
        assert "正文清洗\n两行" in content

    def test_duplicate_identity_rejected(self):
        extraction = build_heritage_extraction([_row(6), _row(6)])
        assert len(extraction.candidates) == 1
        assert extraction.rejections[0].reason == REJECT_DUPLICATE_IDENTITY

    def test_missing_identity_rejected(self):
        extraction = build_heritage_extraction([_row(pk=None)])
        extraction2 = build_heritage_extraction([_row(pk="9")])
        for item in (extraction, extraction2):
            assert item.rejections[0].reason == REJECT_MISSING_IDENTITY
            assert item.rejections[0].source_pk is None

    def test_missing_category_goes_to_aggregate_not_rejection(self):
        extraction = build_heritage_extraction([_row(8, category=None)])
        assert extraction.rejections == ()
        assert dict(extraction.stats.by_category)["(未填写)"] == 1

    def test_image_urls_counted_never_in_corpus(self):
        extraction = build_heritage_extraction([_row(9)])
        assert extraction.stats.main_image_count == 1
        assert extraction.stats.gallery_image_total == 2
        assert extraction.stats.rows_with_gallery == 1
        doc = extraction.candidates[0]
        assert "img.example" not in doc.content
        preview = build_heritage_corpus_preview(
            "heritage-c6-contract", extraction
        )
        assert b"img.example" not in _placeholder_bytes(preview)
        assert extraction.stats.empty_field_counts  # 空字段统计存在

    def test_gallery_empty_counted(self):
        extraction = build_heritage_extraction(
            [_row(10, gallery_image_urls="[]", main_image_url=None)]
        )
        assert extraction.stats.gallery_image_total == 0
        counts = dict(extraction.stats.empty_field_counts)
        assert counts.get("main_image_url") == 1
        assert counts.get("gallery_image_urls") == 1


def _placeholder_bytes(preview) -> bytes:
    """占位许可口径的字节（内部口径；仅供断言 URL 不泄漏进清单）。"""
    from Agent.knowledge.ingestion.heritage_source import _serialize_manifest_lines

    return _serialize_manifest_lines(
        preview.documents, license_statement=HERITAGE_LICENSE_PLACEHOLDER
    )


# ---- 候选模型不可变与 JSON 安全 --------------------------------------------


class TestImmutabilityAndJsonSafety:
    def test_candidate_frozen_and_provenance_deep_frozen(self):
        doc = build_heritage_extraction([_row(11)]).candidates[0]
        with pytest.raises(Exception):
            doc.title = "改"
        with pytest.raises(Exception):
            doc.provenance["source_pk"] = 0
        # sanitized_fields 以 tuple 冻结（不可 append/修改）
        assert isinstance(doc.provenance["sanitized_fields"], tuple)

    def test_provenance_is_json_safe(self):
        doc = build_heritage_extraction([_row(12)]).candidates[0]
        payload = json.dumps(unfreeze_json(doc.provenance), ensure_ascii=False)
        assert json.loads(payload)["source_pk"] == 12

    def test_rejection_reasons_are_closed_enumeration(self):
        from Agent.knowledge.ingestion.heritage_source import HeritageRejection

        with pytest.raises(HeritageSourceError):
            HeritageRejection(source_pk=1, reason="不存在的拒绝原因")


# ---- 预览：确定性与许可门 ---------------------------------------------------


class TestPreviewDeterminismAndLicenseGate:
    def test_same_rows_replay_is_bitwise_stable(self):
        rows = [_row(21), _row(22, description="另一个简介")]
        first = build_heritage_corpus_preview(
            "heritage-c6-contract", build_heritage_extraction(rows)
        )
        second = build_heritage_corpus_preview(
            "heritage-c6-contract",
            build_heritage_extraction(rows, extracted_at="2099-01-01T00:00:00+00:00"),
        )
        assert first.manifest_hash == second.manifest_hash
        assert first.manifest_byte_size == second.manifest_byte_size
        assert first.chunk_count == second.chunk_count
        assert first.document_count == second.document_count
        assert first.stats == second.stats
        assert first.doc_ids == second.doc_ids
        assert first.heritage_ids == second.heritage_ids
        # hash 确为 manifest 字节 SHA-256
        digest = hashlib.sha256(_placeholder_bytes(first)).hexdigest()
        assert first.manifest_hash == digest

    def test_placeholder_license_blocks_manifest_bytes(self):
        preview = build_heritage_corpus_preview(
            "heritage-c6-contract", build_heritage_extraction([_row(21)])
        )
        assert preview.license_is_placeholder is True
        assert preview.manifest_bytes is None
        assert preview.license_statement is None

    def test_confirmed_license_yields_importable_bytes(self):
        extraction = build_heritage_extraction([_row(21)])
        placeholder = build_heritage_corpus_preview(
            "heritage-c6-contract", extraction
        )
        confirmed = placeholder.with_license("合成测试许可声明（非正式语料）")
        assert confirmed.manifest_bytes is not None
        assert confirmed.license_is_placeholder is False
        assert confirmed.manifest_hash != placeholder.manifest_hash
        assert hashlib.sha256(confirmed.manifest_bytes).hexdigest() == (
            confirmed.manifest_hash
        )
        # 与 C5.4 预检管线对齐
        checked = preview_manifest(
            confirmed.manifest_bytes, corpus_id="heritage-c6-contract"
        )
        assert checked.document_count == 1
        assert checked.manifest_hash == confirmed.manifest_hash
        row = json.loads(confirmed.manifest_bytes.decode("utf-8").splitlines()[0])
        assert row["license"] == "合成测试许可声明（非正式语料）"
        assert row["metadata"] == {"heritage_id": "heritage-21"}
        assert row["scope"] == "public"

    def test_license_gate_rejects_blank_and_overlong(self):
        preview = build_heritage_corpus_preview(
            "heritage-c6-contract", build_heritage_extraction([_row(21)])
        )
        with pytest.raises(HeritageSourceError):
            preview.with_license("   ")
        with pytest.raises(HeritageSourceError):
            preview.with_license("x" * 129)

    def test_invalid_corpus_id_fails_before_any_effect(self):
        with pytest.raises(ValueError):
            build_heritage_corpus_preview(
                "非法 CORPUS_ID!", build_heritage_extraction([_row(21)])
            )

    def test_rejections_reported_without_content(self):
        extraction = build_heritage_extraction(
            [_row(21), _row(22, description=""), _row(23, name="")]
        )
        preview = build_heritage_corpus_preview("heritage-c6-contract", extraction)
        assert preview.candidate_count == 1
        assert preview.rejected_count == 2
        assert {r.reason for r in preview.rejected} == {
            REJECT_EMPTY_CONTENT,
            REJECT_MISSING_NAME,
        }
        for rejection in preview.rejected:
            assert "简介" not in str(rejection)

    def test_aggregates_cover_all_readable_rows(self):
        extraction = build_heritage_extraction(
            [
                _row(21),
                _row(22, description="另一个简介", level="省级"),
                _row(23, description=""),  # 拒绝行仍计入聚合
            ]
        )
        preview = build_heritage_corpus_preview("heritage-c6-contract", extraction)
        assert dict(preview.stats.by_level) == {"国家级": 2, "省级": 1}
        assert dict(preview.stats.by_region) == {"陕西西安": 3}
        assert preview.row_count == 3
        assert preview.stats.counted_rows == 3


# ---- 合成端到端：业务行 → manifest → C5.4 管线 → 检索回指 ------------------


def _service() -> tuple[CorpusIngestionService, InMemoryCorpusRevisionStore, dict]:
    store = InMemoryCorpusRevisionStore()
    indexes: dict[str, InMemoryVectorIndex] = {}

    def factory(revision_id):
        return indexes.setdefault(revision_id, InMemoryVectorIndex())

    return CorpusIngestionService(store=store, index_factory=factory), store, indexes


CORPUS_ID = "heritage-c6-e2e"
LICENSE = "合成测试许可声明（B07-C6 契约测试，非正式语料）"


class TestSyntheticEndToEnd:
    async def test_rows_to_retrieval_with_provenance_back_reference(self):
        rows = [
            _row(31),
            _row(32, name="测试剪纸项目", description="剪纸简介文本，关键词凤翔泥塑。"),
        ]
        extraction = build_heritage_extraction(rows)
        preview = build_heritage_corpus_preview(CORPUS_ID, extraction)
        manifest = preview.with_license(LICENSE).manifest_bytes
        assert manifest is not None

        service, store, indexes = _service()
        revision = service.create_revision(
            corpus_id=CORPUS_ID, raw_manifest=manifest,
            corpus_title="C6 合成语料", corpus_description="契约测试专用",
        )
        service.validate_revision(revision.revision_id, raw_manifest=manifest)
        ready = await service.index_revision(
            revision.revision_id,
            raw_manifest=manifest,
            embedding_provider=HashingEmbeddingProvider(),
        )
        assert ready.status == RevisionStatus.READY.value
        service.publish_revision(CORPUS_ID, revision.revision_id)

        from Agent.knowledge.ingestion.ingestion import PublishedCorpusKnowledgeRetriever

        retriever = PublishedCorpusKnowledgeRetriever(
            embedding_provider=HashingEmbeddingProvider(),
            index=indexes[revision.revision_id],
            allowed_scopes=frozenset({"public"}),
            corpus_id=CORPUS_ID,
            revision_id=revision.revision_id,
        )
        result = await retriever.retrieve(
            RetrievalRequest(
                query="凤翔泥塑 关键词", mode=RetrievalMode.VECTOR, top_k=3
            )
        )
        assert result.evidence
        for ev in result.evidence:
            assert ev.heritage_id in preview.heritage_ids
            assert ev.provenance["corpus_id"] == CORPUS_ID
            assert ev.provenance["revision_id"] == revision.revision_id
            assert ev.provenance["heritage_id"] == ev.heritage_id
            assert ev.provenance["doc_id"] == ev.heritage_id
            assert ev.provenance["scope"] == "public"
            assert ev.provenance["title"]

    async def test_scope_fail_closed(self):
        rows = [_row(31)]
        preview = build_heritage_corpus_preview(
            CORPUS_ID, build_heritage_extraction(rows)
        )
        manifest = preview.with_license(LICENSE).manifest_bytes
        service, store, indexes = _service()
        revision = service.create_revision(
            corpus_id=CORPUS_ID, raw_manifest=manifest, corpus_title="t"
        )
        service.validate_revision(revision.revision_id, raw_manifest=manifest)
        await service.index_revision(
            revision.revision_id, raw_manifest=manifest,
            embedding_provider=HashingEmbeddingProvider(),
        )
        service.publish_revision(CORPUS_ID, revision.revision_id)

        from Agent.knowledge.ingestion.ingestion import PublishedCorpusKnowledgeRetriever

        restricted = PublishedCorpusKnowledgeRetriever(
            embedding_provider=HashingEmbeddingProvider(),
            index=indexes[revision.revision_id],
            allowed_scopes=frozenset({"internal"}),
            corpus_id=CORPUS_ID,
            revision_id=revision.revision_id,
        )
        result = await restricted.retrieve(
            RetrievalRequest(query="非遗项目", mode=RetrievalMode.VECTOR, top_k=5)
        )
        assert result.evidence == ()


# ---- 版本与更新/删除失效语义（合成；设计固化，不执行真实导入） --------------


class TestRevisionSemantics:
    async def test_update_and_delete_create_new_revision_without_overwrite(self):
        service, store, indexes = _service()
        v1_rows = [
            _row(41, description="皮影戏专属关键词甲简介。"),
            _row(42, description="木版年画专属关键词乙简介。"),
        ]
        v1 = build_heritage_corpus_preview(
            CORPUS_ID, build_heritage_extraction(v1_rows)
        ).with_license(LICENSE).manifest_bytes
        rev1 = service.create_revision(
            corpus_id=CORPUS_ID, raw_manifest=v1, corpus_title="v1"
        )
        service.validate_revision(rev1.revision_id, raw_manifest=v1)
        await service.index_revision(
            rev1.revision_id, raw_manifest=v1,
            embedding_provider=HashingEmbeddingProvider(),
        )
        service.publish_revision(CORPUS_ID, rev1.revision_id)

        # 更新 41、删除 42、新增 43 → 新 hash → 新 revision
        v2_rows = [
            _row(41, description="皮影戏更新后的简介（版本二）。"),
            _row(43, description="新增社火项目简介。"),
        ]
        v2 = build_heritage_corpus_preview(
            CORPUS_ID, build_heritage_extraction(v2_rows)
        ).with_license(LICENSE).manifest_bytes
        assert v2 != v1
        rev2 = service.create_revision(
            corpus_id=CORPUS_ID, raw_manifest=v2, corpus_title="v2"
        )
        assert rev2.revision_id != rev1.revision_id
        service.validate_revision(rev2.revision_id, raw_manifest=v2)
        await service.index_revision(
            rev2.revision_id, raw_manifest=v2,
            embedding_provider=HashingEmbeddingProvider(),
        )
        service.publish_revision(CORPUS_ID, rev2.revision_id)

        # 旧 revision 不被覆盖（仍 ready，可回滚指针）
        assert store.get_revision(rev1.revision_id).status == (
            RevisionStatus.READY.value
        )
        assert store.get_publication(CORPUS_ID).active_revision_id == rev2.revision_id

        from Agent.knowledge.ingestion.ingestion import PublishedCorpusKnowledgeRetriever

        retriever = PublishedCorpusKnowledgeRetriever(
            embedding_provider=HashingEmbeddingProvider(),
            index=indexes[rev2.revision_id],
            allowed_scopes=frozenset({"public"}),
            corpus_id=CORPUS_ID,
            revision_id=rev2.revision_id,
        )
        result = await retriever.retrieve(
            RetrievalRequest(query="皮影戏", mode=RetrievalMode.VECTOR, top_k=10)
        )
        assert result.evidence
        for ev in result.evidence:
            assert "版本二" in ev.content or ev.heritage_id == "heritage-43"
        # 被删除条目（heritage-42）不在新发布索引中：其专属内容与 identity
        # 均不会出现在检索 evidence（哈希替身无阈值，故按内容断言而非空集）
        deleted = await retriever.retrieve(
            RetrievalRequest(
                query="木版年画专属关键词乙", mode=RetrievalMode.VECTOR, top_k=10
            )
        )
        for ev in deleted.evidence:
            assert ev.heritage_id != "heritage-42"
            assert "关键词乙" not in ev.content

        # 同 hash 重放幂等：v1 字节再次导入返回既有 revision，不新建不覆盖
        again = service.create_revision(
            corpus_id=CORPUS_ID, raw_manifest=v1, corpus_title="v1 replay"
        )
        assert again.revision_id == rev1.revision_id
