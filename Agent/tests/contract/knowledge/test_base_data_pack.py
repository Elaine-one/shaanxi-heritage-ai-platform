# -*- coding: utf-8 -*-
"""基础数据私有快照包契约测试（全部合成数据；不读取真实业务库/媒体）。

覆盖面：

- 导出 hash 确定性（同内容重复导出同 hash；created_at/source 不参与）；
- pack 校验拒绝：路径穿越、缺媒体、坏 sha256、重复 ID、白名单外字段、
  content_hash 篡改、counts 不符；
- 受控导入：空表全量插入、幂等重入零动作、同 id 不同内容冲突拒绝、
  受保护库 fail-closed、gallery JSON 序列化差异不算冲突；
- 语料清单：pack → 严格 manifest（复用 heritage_source 管线）可预检、
  占位许可 fail-closed；
- 旧版本回滚：发布指针切回仍处 ready 的旧 revision（复用
  ``CorpusIngestionService`` 状态机与内存 store）；
- 四向验证：一致状态通过；逐类不一致（pack↔MySQL 缺行/多行/字段差异、
  语料 hash/状态/索引计数/doc 集合、Neo4j 节点缺失/多出/属性差异/指纹
  不一致）均能被发现。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from Agent.knowledge.ingestion.base_data_pack import (
    BaseDataPackError,
    CorpusIndexState,
    MANIFEST_FILE_NAME,
    PACK_FIELD_WHITELIST,
    PROJECTS_FILE_NAME,
    build_corpus_preview,
    build_snapshot,
    canonical_json,
    collect_media_references,
    detect_content_conflicts,
    apply_import,
    heritage_id_for,
    load_pack,
    plan_import,
    validate_pack_dir,
    verify_four_way,
    write_snapshot_pack,
)
from Agent.knowledge.ingestion.ingest import DEFAULT_SCOPES, preview_manifest
from Agent.knowledge.ingestion.ingestion import CorpusIngestionService, InMemoryCorpusRevisionStore

# ---- 合成夹具（全部合成数据；不触碰真实业务库/媒体） -------------------------


def _synth_row(pk: int, *, description: str = "合成描述", name: str = "合成项目") -> dict:
    row = {
        "id": pk,
        "name": f"{name}{pk}",
        "pinyin_name": f"hecheng{pk}",
        "level": "省级" if pk % 2 else "国家级",
        "category": "传统技艺",
        "region": "合成市",
        "batch": "第五批",
        "description": f"{description}{pk}",
        "history": None,
        "features": "特征文本",
        "value": None,
        "status": None,
        "protection_measures": None,
        "inheritors": None,
        "related_works": None,
        "main_image_url": f"/media/heritage_images/synth/{pk}/1.jpg",
        "gallery_image_urls": json.dumps(
            [f"/media/heritage_images/synth/{pk}/2.jpg",
             f"/media/heritage_images/synth/{pk}/3.jpg"],
            ensure_ascii=False,
        ),
        "latitude": 34.26 + pk / 1000,
        "longitude": 108.94 + pk / 1000,
    }
    assert set(row) == set(PACK_FIELD_WHITELIST)
    return row


def _write_media(base: Path, relative_path: str, payload: bytes) -> Path:
    path = base / Path(*relative_path.split("/"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _synth_media_payload(pk: int, index: int) -> bytes:
    return f"synthetic-image-{pk}-{index}".encode("utf-8")


def _prepare_media(root: Path, rows: list[dict]) -> None:
    for row in rows:
        pk = row["id"]
        _write_media(root, f"media/heritage_images/synth/{pk}/1.jpg",
                     _synth_media_payload(pk, 1))
        for index in (2, 3):
            _write_media(root, f"media/heritage_images/synth/{pk}/{index}.jpg",
                         _synth_media_payload(pk, index))


def _build_pack(tmp_path: Path, rows: list[dict], *, media_root: Path | None = None,
                pack_version: str = "raw-test", created_at: str = "2026-01-01T00:00:00Z") -> Path:
    media = media_root if media_root is not None else tmp_path / "source_media"
    _prepare_media(media, rows)
    export = build_snapshot(
        rows, media, pack_version=pack_version,
        source={"database": "synth_db", "table": "synth_table"},
        created_at=created_at,
    )
    pack_dir = tmp_path / "pack"
    write_snapshot_pack(export, pack_dir)
    return pack_dir


@pytest.fixture()
def synth_rows() -> list[dict]:
    return [_synth_row(pk) for pk in (1, 2, 3)]


# ---- 导出与 hash 确定性 ------------------------------------------------------


class TestSnapshotDeterminism:
    def test_repeat_export_same_content_hash(self, tmp_path, synth_rows):
        media = tmp_path / "m"
        _prepare_media(media, synth_rows)
        first = build_snapshot(synth_rows, media, pack_version="raw-test",
                               source={"database": "d"}, created_at="2026-01-01T00:00:00Z")
        second = build_snapshot(synth_rows, media, pack_version="raw-test",
                                source={"database": "d"}, created_at="2026-02-02T12:34:56Z")
        assert first.content_hash == second.content_hash
        assert first.projects_bytes == second.projects_bytes
        assert [entry.sha256 for entry in first.manifest.media] == \
               [entry.sha256 for entry in second.manifest.media]

    def test_created_at_and_source_excluded_from_hash(self, tmp_path, synth_rows):
        media = tmp_path / "m"
        _prepare_media(media, synth_rows)
        base = build_snapshot(synth_rows, media, pack_version="raw-test",
                              source={"database": "d"}, created_at="2026-01-01T00:00:00Z")
        other = build_snapshot(synth_rows, media, pack_version="raw-test",
                               source={"database": "其他源", "machine": "host-a"},
                               created_at="2099-12-31T00:00:00Z")
        assert base.content_hash == other.content_hash

    def test_content_change_changes_hash(self, tmp_path, synth_rows):
        media = tmp_path / "m"
        _prepare_media(media, synth_rows)
        base = build_snapshot(synth_rows, media, pack_version="raw-test",
                              source={"database": "d"}, created_at="2026-01-01T00:00:00Z")
        changed_rows = [dict(row) for row in synth_rows]
        changed_rows[0]["description"] = "内容已变更"
        changed = build_snapshot(changed_rows, media, pack_version="raw-test",
                                 source={"database": "d"}, created_at="2026-01-01T00:00:00Z")
        assert base.content_hash != changed.content_hash

    def test_heritage_id_lexeme(self):
        assert heritage_id_for(7) == "heritage-7"
        with pytest.raises(BaseDataPackError):
            heritage_id_for(0)
        with pytest.raises(BaseDataPackError):
            heritage_id_for(True)


# ---- pack 校验拒绝矩阵 --------------------------------------------------------


class TestPackValidation:
    def test_valid_pack_loads(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        report = validate_pack_dir(pack_dir)
        assert report.ok, report.errors
        snapshot = load_pack(pack_dir)
        assert snapshot.project_count == 3
        assert {row["heritage_id"] for row in snapshot.projects} == {
            "heritage-1", "heritage-2", "heritage-3"
        }
        assert len(snapshot.manifest.media) == 9

    def test_path_traversal_rejected(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        manifest = json.loads((pack_dir / MANIFEST_FILE_NAME).read_text(encoding="utf-8"))
        manifest["media"].append({
            "relative_path": "media/../secrets.txt", "size": 3, "sha256": "0" * 64,
            "referenced_by": [{"heritage_id": "heritage-1", "field": "main_image_url"}],
        })
        (pack_dir / MANIFEST_FILE_NAME).write_text(
            canonical_json_pretty(manifest), encoding="utf-8"
        )
        report = validate_pack_dir(pack_dir)
        assert not report.ok
        assert any("不安全" in error for error in report.errors)

    def test_missing_media_rejected(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        (pack_dir / "media" / "heritage_images" / "synth" / "1" / "1.jpg").unlink()
        report = validate_pack_dir(pack_dir)
        assert not report.ok
        assert any("缺失" in error for error in report.errors)

    def test_corrupted_sha_rejected(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        target = pack_dir / "media" / "heritage_images" / "synth" / "2" / "2.jpg"
        target.write_bytes(b"tampered-payload")
        report = validate_pack_dir(pack_dir)
        assert not report.ok
        assert any("sha256" in error for error in report.errors)

    def test_duplicate_identity_rejected(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        projects_path = pack_dir / PROJECTS_FILE_NAME
        lines = projects_path.read_text(encoding="utf-8").splitlines()
        lines.append(lines[0])
        projects_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        report = validate_pack_dir(pack_dir)
        assert not report.ok
        assert any("重复" in error for error in report.errors)

    def test_unknown_field_rejected(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        projects_path = pack_dir / PROJECTS_FILE_NAME
        lines = projects_path.read_text(encoding="utf-8").splitlines()
        payload = json.loads(lines[0])
        payload["is_published"] = True
        lines[0] = canonical_json(payload)
        projects_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        report = validate_pack_dir(pack_dir)
        assert not report.ok
        assert any("白名单" in error for error in report.errors)

    def test_tampered_content_hash_rejected(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        manifest_path = pack_dir / MANIFEST_FILE_NAME
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["content_hash"] = "f" * 64
        manifest_path.write_text(canonical_json_pretty(manifest), encoding="utf-8")
        report = validate_pack_dir(pack_dir)
        assert not report.ok
        assert any("content_hash" in error for error in report.errors)

    def test_counts_mismatch_rejected(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        manifest_path = pack_dir / MANIFEST_FILE_NAME
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["counts"]["projects"] = 99
        manifest_path.write_text(canonical_json_pretty(manifest), encoding="utf-8")
        report = validate_pack_dir(pack_dir)
        assert not report.ok
        assert any("counts" in error for error in report.errors)

    def test_dangling_media_reference_rejected(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        manifest_path = pack_dir / MANIFEST_FILE_NAME
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["media"][0]["referenced_by"].append(
            {"heritage_id": "heritage-999", "field": "main_image_url"}
        )
        manifest_path.write_text(canonical_json_pretty(manifest), encoding="utf-8")
        report = validate_pack_dir(pack_dir)
        assert not report.ok
        assert any("不存在的项目" in error for error in report.errors)

    def test_external_reference_rejected_at_export(self, tmp_path, synth_rows):
        rows = [dict(row) for row in synth_rows]
        rows[0]["main_image_url"] = "https://cdn.example.com/elsewhere.jpg"
        with pytest.raises(BaseDataPackError):
            build_snapshot(rows, tmp_path / "m", pack_version="raw-test",
                           source={"database": "d"}, created_at="2026-01-01T00:00:00Z")


def canonical_json_pretty(value) -> str:
    import json as _json

    return _json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


# ---- 受控导入 ----------------------------------------------------------------


class _FakeCursor:
    def __init__(self, log: list):
        self._log = log

    def executemany(self, sql, payload):
        self._log.append(("executemany", sql, list(payload)))
        return len(payload)

    def execute(self, sql, payload=None):
        self._log.append(("execute", sql, payload))

    def close(self):
        self._log.append(("close",))


class _FakeConnection:
    def __init__(self):
        self.log: list = []
        self.committed = False

    def cursor(self):
        return _FakeCursor(self.log)

    def commit(self):
        self.committed = True

    def rollback(self):
        pass


class TestControlledImport:
    def test_empty_target_inserts_all(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        pack = load_pack(pack_dir)
        plan = plan_import(pack, [], target_database="heritage_pack_test_x")
        assert plan.executable and plan.mode == "empty"
        assert len(plan.inserts) == 3
        connection = _FakeConnection()
        result = apply_import(connection, plan)
        assert result["inserted"] == 3
        assert connection.committed
        sql = connection.log[0][1]
        columns = sql.split("(")[1].split(")")[0].split(", ")
        assert tuple(columns) == PACK_FIELD_WHITELIST

    def test_reimport_idempotent(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        pack = load_pack(pack_dir)
        plan = plan_import(pack, [dict(row) for row in pack.projects],
                           target_database="heritage_pack_test_x")
        assert plan.executable and plan.mode == "idempotent"
        assert plan.inserts == ()
        connection = _FakeConnection()
        result = apply_import(connection, plan)
        assert result["inserted"] == 0
        assert not any(kind == "executemany" for kind, *_ in connection.log)

    def test_partial_target_is_conflict_not_fake_idempotent(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        pack = load_pack(pack_dir)
        existing = [dict(row) for row in pack.projects[:2]]
        plan = plan_import(pack, existing, target_database="heritage_pack_test_x")
        assert plan.mode == "conflict" and not plan.executable
        assert any("id=3" in conflict for conflict in plan.conflicts)
        assert plan.inserts == ()

    def test_conflicting_content_rejected(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        pack = load_pack(pack_dir)
        existing = [dict(row) for row in pack.projects]
        existing[1]["description"] = "目标库已有人工修订"
        conflicts = detect_content_conflicts(pack.projects, existing)
        assert conflicts and "id=2" in conflicts[0]
        plan = plan_import(pack, existing, target_database="heritage_pack_test_x")
        assert plan.mode == "conflict" and not plan.executable
        with pytest.raises(BaseDataPackError):
            apply_import(_FakeConnection(), plan)

    def test_extra_db_row_is_conflict(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        pack = load_pack(pack_dir)
        existing = [dict(row) for row in pack.projects]
        extra = dict(existing[0])
        extra["id"] = 42
        existing.append(extra)
        plan = plan_import(pack, existing, target_database="heritage_pack_test_x")
        assert plan.mode == "conflict"
        assert any("id=42" in conflict for conflict in plan.conflicts)

    def test_gallery_serialization_difference_not_conflict(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        pack = load_pack(pack_dir)
        existing = [dict(row) for row in pack.projects]
        parsed = json.loads(existing[0]["gallery_image_urls"])
        existing[0]["gallery_image_urls"] = json.dumps(parsed, ensure_ascii=False, indent=2)
        assert detect_content_conflicts(pack.projects, existing) == ()

    def test_protected_database_rejected(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        pack = load_pack(pack_dir)
        for protected in ("heritage_db", "heritage_agent_v1"):
            with pytest.raises(BaseDataPackError):
                plan_import(pack, [], target_database=protected)


# ---- 语料清单（复用 heritage_source 严格管线） ---------------------------------


class TestCorpusManifest:
    def test_pack_builds_importable_manifest(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        pack = load_pack(pack_dir)
        preview = build_corpus_preview(pack, "heritage-synth-corpus",
                                       license_statement="合成许可声明")
        assert preview.manifest_bytes is not None
        assert preview.document_count == 3
        assert set(preview.doc_ids) == {"heritage-1", "heritage-2", "heritage-3"}
        rechecked = preview_manifest(
            preview.manifest_bytes, corpus_id="heritage-synth-corpus",
            allowed_scopes=DEFAULT_SCOPES,
        )
        assert rechecked.manifest_hash == preview.manifest_hash
        assert rechecked.chunk_count == preview.chunk_count

    def test_placeholder_license_fails_closed(self, tmp_path, synth_rows):
        pack_dir = _build_pack(tmp_path, synth_rows)
        pack = load_pack(pack_dir)
        preview = build_corpus_preview(pack, "heritage-synth-corpus")
        assert preview.manifest_bytes is None
        assert preview.license_is_placeholder


# ---- 旧版本回滚（发布指针切回 ready 旧 revision） -------------------------------


class _FakeVectorIndex:
    def __init__(self):
        self.chunks: list = []

    async def add(self, chunks, vectors):
        for chunk in chunks:
            self.chunks.append(chunk.chunk_id)

    async def count(self):
        return len(self.chunks)


class TestRollback:
    def _service(self):
        store = InMemoryCorpusRevisionStore()
        indexes: dict[str, _FakeVectorIndex] = {}
        service = CorpusIngestionService(
            store=store,
            index_factory=lambda revision_id: indexes.setdefault(
                revision_id, _FakeVectorIndex()
            ),
        )
        return store, service, indexes

    def _revision(self, service, corpus_id: str, description: str):
        lines = canonical_json({
            "doc_id": "heritage-1", "title": "合成项目", "content": description,
            "scope": "public", "language": "zh", "source": "合成", "license": "合成许可",
            "metadata": {"heritage_id": "heritage-1"},
        })
        raw = (lines + "\n").encode("utf-8")
        record = service.create_revision(
            corpus_id=corpus_id, raw_manifest=raw, corpus_title="合成语料"
        )
        service.validate_revision(record.revision_id, raw_manifest=raw)
        return raw, record

    def test_publish_pointer_back_to_old_ready_revision(self):
        store, service, _ = self._service()
        corpus_id = "heritage-synth-corpus"
        raw_a, record_a = self._revision(service, corpus_id, "版本 A 正文")
        raw_b, record_b = self._revision(service, corpus_id, "版本 B 正文")
        assert record_a.revision_id != record_b.revision_id

        # 用状态机推进到 ready（内存索引替身；本测试只验证指针回滚语义）。
        store.transition_status(
            record_a.revision_id, "validated", "indexing", now="2026-01-01T00:00:00Z"
        )
        store.transition_status(
            record_a.revision_id, "indexing", "ready", chunk_count=1, now="2026-01-01T00:00:01Z"
        )
        store.transition_status(
            record_b.revision_id, "validated", "indexing", now="2026-01-01T00:00:02Z"
        )
        store.transition_status(
            record_b.revision_id, "indexing", "ready", chunk_count=1, now="2026-01-01T00:00:03Z"
        )
        service.publish_revision(corpus_id, record_b.revision_id)
        assert store.get_publication(corpus_id).active_revision_id == record_b.revision_id

        # 回滚 = 指针切回仍处于 ready 的旧 revision；revision 行不改写。
        service.publish_revision(corpus_id, record_a.revision_id)
        publication = store.get_publication(corpus_id)
        assert publication.active_revision_id == record_a.revision_id
        assert store.get_revision(record_a.revision_id).status == "ready"
        assert store.get_revision(record_b.revision_id).status == "ready"

    def test_publish_non_ready_revision_rejected(self):
        _, service, _ = self._service()
        corpus_id = "heritage-synth-corpus"
        raw, record = self._revision(service, corpus_id, "仅 validated 正文")
        with pytest.raises(Exception):
            service.publish_revision(corpus_id, record.revision_id)


# ---- 四向一致性验证 ------------------------------------------------------------


def _consistent_state(pack) -> tuple:
    preview = build_corpus_preview(pack, "heritage-synth-corpus",
                                   license_statement="合成许可声明")
    state = CorpusIndexState(
        publication_revision_id="rev-1", revision_status="ready",
        manifest_hash=preview.manifest_hash, chunk_count=preview.chunk_count,
        collection_name="kb-rev-1", index_exists=True,
        index_chunk_count=preview.chunk_count, index_doc_ids=tuple(preview.doc_ids),
    )
    return preview, state


class TestFourWayVerification:
    def test_consistent_state_passes(self, tmp_path, synth_rows):
        pack = load_pack(_build_pack(tmp_path, synth_rows))
        preview, state = _consistent_state(pack)
        graph_rows = [dict(row) for row in pack.projects]
        report = verify_four_way(
            pack, mysql_rows=[dict(row) for row in pack.projects],
            graph_rows=graph_rows, corpus_state=state,
            expected_manifest_hash=preview.manifest_hash,
            expected_doc_ids=preview.doc_ids,
            expected_chunk_count=preview.chunk_count,
            expected_graph_fingerprint="a" * 64, stored_graph_fingerprint="a" * 64,
        )
        assert report.ok, [finding.code for finding in report.findings]

    def test_mysql_row_missing_detected(self, tmp_path, synth_rows):
        pack = load_pack(_build_pack(tmp_path, synth_rows))
        preview, state = _consistent_state(pack)
        mysql_rows = [dict(row) for row in pack.projects][:-1]
        report = verify_four_way(
            pack, mysql_rows=mysql_rows, graph_rows=None, corpus_state=None,
            expected_manifest_hash=preview.manifest_hash,
            expected_doc_ids=preview.doc_ids, expected_chunk_count=preview.chunk_count,
        )
        assert not report.ok
        assert any(f.code == "row_missing_in_mysql" and f.detail == "id=3"
                   for f in report.findings)
        assert any(f.code == "skipped" and f.direction == "corpus_index"
                   for f in report.findings)

    def test_mysql_field_mismatch_detected(self, tmp_path, synth_rows):
        pack = load_pack(_build_pack(tmp_path, synth_rows))
        preview, state = _consistent_state(pack)
        mysql_rows = [dict(row) for row in pack.projects]
        mysql_rows[0]["level"] = "市级"
        report = verify_four_way(
            pack, mysql_rows=mysql_rows, graph_rows=None, corpus_state=None,
            expected_manifest_hash=preview.manifest_hash,
            expected_doc_ids=preview.doc_ids, expected_chunk_count=preview.chunk_count,
        )
        codes = [f.code for f in report.findings]
        assert "field_mismatch" in codes
        mismatch = next(f for f in report.findings if f.code == "field_mismatch")
        assert "level" in mismatch.detail and "id=1" in mismatch.detail

    def test_mysql_extra_row_detected(self, tmp_path, synth_rows):
        pack = load_pack(_build_pack(tmp_path, synth_rows))
        preview, state = _consistent_state(pack)
        mysql_rows = [dict(row) for row in pack.projects]
        extra = dict(mysql_rows[0])
        extra["id"] = 77
        mysql_rows.append(extra)
        report = verify_four_way(
            pack, mysql_rows=mysql_rows, graph_rows=None, corpus_state=None,
            expected_manifest_hash=preview.manifest_hash,
            expected_doc_ids=preview.doc_ids, expected_chunk_count=preview.chunk_count,
        )
        assert any(f.code == "row_extra_in_mysql" and f.detail == "id=77"
                   for f in report.findings)

    def test_corpus_manifest_hash_mismatch_detected(self, tmp_path, synth_rows):
        pack = load_pack(_build_pack(tmp_path, synth_rows))
        preview, state = _consistent_state(pack)
        tampered = CorpusIndexState(
            publication_revision_id="rev-1", revision_status="ready",
            manifest_hash="b" * 64, chunk_count=preview.chunk_count,
            collection_name="kb-rev-1", index_exists=True,
            index_chunk_count=preview.chunk_count,
            index_doc_ids=tuple(preview.doc_ids),
        )
        report = verify_four_way(
            pack, mysql_rows=[dict(row) for row in pack.projects],
            graph_rows=None, corpus_state=tampered,
            expected_manifest_hash=preview.manifest_hash,
            expected_doc_ids=preview.doc_ids, expected_chunk_count=preview.chunk_count,
        )
        assert any(f.code == "manifest_hash_mismatch" for f in report.findings)

    def test_revision_not_ready_detected(self, tmp_path, synth_rows):
        pack = load_pack(_build_pack(tmp_path, synth_rows))
        preview, state = _consistent_state(pack)
        indexing = CorpusIndexState(
            publication_revision_id="rev-1", revision_status="indexing",
            manifest_hash=preview.manifest_hash, chunk_count=preview.chunk_count,
            collection_name="kb-rev-1", index_exists=True,
            index_chunk_count=preview.chunk_count,
            index_doc_ids=tuple(preview.doc_ids),
        )
        report = verify_four_way(
            pack, mysql_rows=[dict(row) for row in pack.projects],
            graph_rows=None, corpus_state=indexing,
            expected_manifest_hash=preview.manifest_hash,
            expected_doc_ids=preview.doc_ids, expected_chunk_count=preview.chunk_count,
        )
        assert any(f.code == "revision_not_ready" for f in report.findings)

    def test_index_count_and_doc_drift_detected(self, tmp_path, synth_rows):
        pack = load_pack(_build_pack(tmp_path, synth_rows))
        preview, state = _consistent_state(pack)
        drifted = CorpusIndexState(
            publication_revision_id="rev-1", revision_status="ready",
            manifest_hash=preview.manifest_hash, chunk_count=preview.chunk_count,
            collection_name="kb-rev-1", index_exists=True,
            index_chunk_count=preview.chunk_count - 1,
            index_doc_ids=tuple(preview.doc_ids)[:-1],
        )
        report = verify_four_way(
            pack, mysql_rows=[dict(row) for row in pack.projects],
            graph_rows=None, corpus_state=drifted,
            expected_manifest_hash=preview.manifest_hash,
            expected_doc_ids=preview.doc_ids, expected_chunk_count=preview.chunk_count,
        )
        codes = [f.code for f in report.findings]
        assert "index_count_mismatch" in codes
        assert "index_doc_missing" in codes

    def test_no_publication_detected(self, tmp_path, synth_rows):
        pack = load_pack(_build_pack(tmp_path, synth_rows))
        preview, _ = _consistent_state(pack)
        empty = CorpusIndexState(
            publication_revision_id=None, revision_status=None, manifest_hash=None,
            chunk_count=None, collection_name=None, index_exists=False,
            index_chunk_count=None, index_doc_ids=(),
        )
        report = verify_four_way(
            pack, mysql_rows=[dict(row) for row in pack.projects],
            graph_rows=None, corpus_state=empty,
            expected_manifest_hash=preview.manifest_hash,
            expected_doc_ids=preview.doc_ids, expected_chunk_count=preview.chunk_count,
        )
        assert any(f.code == "no_publication" for f in report.findings)

    def test_graph_node_drift_detected(self, tmp_path, synth_rows):
        pack = load_pack(_build_pack(tmp_path, synth_rows))
        preview, state = _consistent_state(pack)
        mysql_rows = [dict(row) for row in pack.projects]

        missing = mysql_rows[:-1]
        report = verify_four_way(
            pack, mysql_rows=mysql_rows, graph_rows=missing, corpus_state=state,
            expected_manifest_hash=preview.manifest_hash,
            expected_doc_ids=preview.doc_ids, expected_chunk_count=preview.chunk_count,
        )
        assert any(f.direction == "graph" and f.code == "node_missing" and f.detail == "id=3"
                   for f in report.findings)

        extra = [dict(row) for row in mysql_rows]
        extra_row = dict(extra[0])
        extra_row["id"] = 99
        extra.append(extra_row)
        report = verify_four_way(
            pack, mysql_rows=mysql_rows, graph_rows=extra, corpus_state=state,
            expected_manifest_hash=preview.manifest_hash,
            expected_doc_ids=preview.doc_ids, expected_chunk_count=preview.chunk_count,
        )
        assert any(f.code == "node_extra" and f.detail == "id=99" for f in report.findings)

        altered = [dict(row) for row in mysql_rows]
        altered[0]["region"] = "别的城市"
        report = verify_four_way(
            pack, mysql_rows=mysql_rows, graph_rows=altered, corpus_state=state,
            expected_manifest_hash=preview.manifest_hash,
            expected_doc_ids=preview.doc_ids, expected_chunk_count=preview.chunk_count,
        )
        mismatch = next(f for f in report.findings if f.code == "node_field_mismatch")
        assert "region" in mismatch.detail

    def test_graph_fingerprint_mismatch_detected(self, tmp_path, synth_rows):
        pack = load_pack(_build_pack(tmp_path, synth_rows))
        preview, state = _consistent_state(pack)
        report = verify_four_way(
            pack, mysql_rows=[dict(row) for row in pack.projects],
            graph_rows=[dict(row) for row in pack.projects], corpus_state=state,
            expected_manifest_hash=preview.manifest_hash,
            expected_doc_ids=preview.doc_ids, expected_chunk_count=preview.chunk_count,
            expected_graph_fingerprint="a" * 64, stored_graph_fingerprint="b" * 64,
        )
        assert any(f.code == "fingerprint_mismatch" for f in report.findings)

    def test_summary_groups_findings(self, tmp_path, synth_rows):
        pack = load_pack(_build_pack(tmp_path, synth_rows))
        preview, state = _consistent_state(pack)
        mysql_rows = [dict(row) for row in pack.projects][:-1]
        report = verify_four_way(
            pack, mysql_rows=mysql_rows, graph_rows=None, corpus_state=None,
            expected_manifest_hash=preview.manifest_hash,
            expected_doc_ids=preview.doc_ids, expected_chunk_count=preview.chunk_count,
        )
        summary = report.summary()
        assert not summary["ok"]
        assert "pack_mysql" in summary["findings_by_direction"]
        assert summary["project_count"] == 3


# ---- 媒体引用收集（白名单与稳定排序） ------------------------------------------


class TestMediaReferences:
    def test_collect_media_references_sorted_and_deduped(self, tmp_path, synth_rows):
        rows = [dict(row) for row in synth_rows]
        rows[1]["gallery_image_urls"] = json.dumps(
            ["/media/heritage_images/synth/2/3.jpg",
             "/media/heritage_images/synth/2/2.jpg"],
            ensure_ascii=False,
        )
        refs = collect_media_references(rows)
        assert len(refs) == 9
        ordered_paths = list(refs)
        assert ordered_paths == sorted(ordered_paths)
        for path, entry_refs in refs.items():
            entry_ids = [ref["heritage_id"] for ref in entry_refs]
            assert entry_ids == sorted(entry_ids)

    def test_traversal_url_unresolvable(self):
        from Agent.knowledge.ingestion.base_data_pack import resolve_media_relative_path

        assert resolve_media_relative_path("/media/heritage_images/a/../../x.jpg") is None
        assert resolve_media_relative_path("https://cdn.example.com/a.jpg") is None
        assert resolve_media_relative_path(
            "/media/heritage_images/a/1.jpg"
        ) == "media/heritage_images/a/1.jpg"


# ---- 媒体恢复（显式目标、幂等、不覆盖冲突） ----------------------------------


class TestMediaRestore:
    def test_plan_and_apply_copy_missing_only_and_are_idempotent(self, tmp_path, synth_rows):
        from Agent.knowledge.ingestion.base_data_pack import apply_media_restore, plan_media_restore

        pack_dir = _build_pack(tmp_path, synth_rows)
        target = tmp_path / "deploy_media"
        plan = plan_media_restore(pack_dir, target)
        assert len(plan.to_copy) == len(synth_rows) * 3
        assert not plan.identical and not plan.conflicts
        result = apply_media_restore(plan)
        assert result == {"copied": len(synth_rows) * 3, "identical": 0, "conflicts": 0}
        assert (target / "heritage_images" / "synth" / "1" / "1.jpg").is_file()
        again = plan_media_restore(pack_dir, target)
        assert not again.to_copy and len(again.identical) == len(synth_rows) * 3
        assert apply_media_restore(again) == {
            "copied": 0, "identical": len(synth_rows) * 3, "conflicts": 0,
        }

    def test_conflicting_existing_media_is_never_overwritten(self, tmp_path, synth_rows):
        from Agent.knowledge.ingestion.base_data_pack import apply_media_restore, plan_media_restore

        pack_dir = _build_pack(tmp_path, synth_rows)
        target = tmp_path / "deploy_media"
        existing = _write_media(target, "heritage_images/synth/1/1.jpg", b"other-content")
        with pytest.raises(BaseDataPackError):
            apply_media_restore(plan_media_restore(pack_dir, target))
        assert existing.read_bytes() == b"other-content"

    def test_target_inside_pack_is_rejected(self, tmp_path, synth_rows):
        from Agent.knowledge.ingestion.base_data_pack import plan_media_restore

        pack_dir = _build_pack(tmp_path, synth_rows)
        with pytest.raises(BaseDataPackError):
            plan_media_restore(pack_dir, pack_dir / "nested")


def test_media_duplicate_error_text_does_not_skip_content_hash_check(tmp_path):
    """媒体路径重复的错误文案不得作为跳过 content_hash 重算的控制条件。"""
    rows = [_synth_row(1), _synth_row(2)]
    pack_dir = _build_pack(tmp_path, rows)
    manifest_path = pack_dir / MANIFEST_FILE_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["media"].append(dict(manifest["media"][0]))
    manifest["content_hash"] = "f" * 64
    manifest_path.write_text(canonical_json_pretty(manifest), encoding="utf-8")
    report = validate_pack_dir(pack_dir)
    assert not report.ok
    assert any("媒体路径重复" in error for error in report.errors)
    assert any("content_hash" in error for error in report.errors)
