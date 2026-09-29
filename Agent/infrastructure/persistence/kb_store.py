# -*- coding: utf-8 -*-
"""CorpusRevisionStore 的 MySQL 实现（B07-C5.4，v5 ``kb_*`` 表）。

知识语料版本管理元数据的持久化 owner（`heritage_agent_v1` v5 迁移）：
- ``kb_corpora``：corpus 元数据（upsert 保留 created_at）；
- ``kb_revisions``：不可变 revision 元数据（状态机 CAS 推进；内容 hash、
  计数、collection 名、失败摘要；**不存任何正文副本**——chunk 正文与
  embedding 唯一存于独立知识索引 per-revision collection）；
- ``kb_publications``：per-corpus 发布指针单行（发布/回滚只 upsert 指针，
  不改写 revision 行）。

边界：
- ``transition_status``：乐观并发状态推进（``UPDATE ... WHERE revision_id
  = %s AND status = %s``），行数 0 即前置条件不满足（稳定拒绝，不重试）；
  可选字段 None = 保留旧值（与 ``Agent.knowledge.ingestion`` 协议语义一致）；
- ``create_revision``：重复主键拒绝覆盖（IntegrityError → 固定文案）；
- 全部查询参数化；时间戳 ``utc_now().isoformat()``（ISO UTC，VARCHAR(64)）；
  跨库外键不存在（corpus/revision 归属由服务层校验）；
- **不提供**全表清空/删除/截断方法；失败清理仅经服务层 ``discard_failed_index``
  作用于独立索引 collection，与本 store 无关。
"""

from __future__ import annotations

import pymysql

from Agent.core.contracts import utc_now
from Agent.knowledge.ingestion import (
    CorpusIngestionError,
    CorpusRecord,
    PublicationRecord,
    RevisionRecord,
)

from .connection import PersistenceConnectionPool

__all__ = ["MySqlKnowledgeCorpusStore"]


class MySqlKnowledgeCorpusStore:
    """v5 ``kb_*`` 元数据表 store（实现 ``CorpusRevisionStore`` 协议）。"""

    def __init__(self, pool: PersistenceConnectionPool) -> None:
        self._pool = pool

    # ---- corpus ----------------------------------------------------------

    def upsert_corpus(
        self, corpus_id: str, title: str, description: str | None, now: str
    ) -> None:
        with self._pool.transaction() as cur:
            cur.execute(
                """
                INSERT INTO kb_corpora
                    (corpus_id, title, description, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    title = VALUES(title),
                    description = VALUES(description),
                    updated_at = VALUES(updated_at)
                """,
                (corpus_id, title, description, now, now),
            )

    def get_corpus(self, corpus_id: str) -> CorpusRecord | None:
        with self._pool.transaction() as cur:
            cur.execute(
                """
                SELECT corpus_id, title, description, created_at, updated_at
                FROM kb_corpora WHERE corpus_id = %s
                """,
                (corpus_id,),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return CorpusRecord(
            corpus_id=row[0],
            title=row[1],
            description=row[2],
            created_at=row[3],
            updated_at=row[4],
        )

    # ---- revision ----------------------------------------------------------

    def create_revision(self, revision: RevisionRecord) -> None:
        try:
            with self._pool.transaction() as cur:
                cur.execute(
                    """
                    INSERT INTO kb_revisions
                        (revision_id, corpus_id, status, source_manifest_hash,
                         document_count, chunk_count, collection_name,
                         error_summary, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        revision.revision_id,
                        revision.corpus_id,
                        revision.status,
                        revision.source_manifest_hash,
                        revision.document_count,
                        revision.chunk_count,
                        revision.collection_name,
                        revision.error_summary,
                        revision.created_at,
                        revision.updated_at,
                    ),
                )
        except pymysql.err.IntegrityError as exc:
            raise CorpusIngestionError("revision 已存在，拒绝覆盖写入") from exc

    def get_revision(self, revision_id: str) -> RevisionRecord | None:
        with self._pool.transaction() as cur:
            cur.execute(
                self._SELECT_REVISION + " WHERE revision_id = %s",
                (revision_id,),
            )
            row = cur.fetchone()
        return self._revision_or_none(row)

    def find_revision_by_hash(
        self, corpus_id: str, manifest_hash: str, *, exclude_failed: bool
    ) -> RevisionRecord | None:
        sql = (
            self._SELECT_REVISION
            + " WHERE corpus_id = %s AND source_manifest_hash = %s"
        )
        params: list = [corpus_id, manifest_hash]
        if exclude_failed:
            sql += " AND status != %s"
            params.append("failed")
        sql += " ORDER BY created_at, revision_id LIMIT 1"
        with self._pool.transaction() as cur:
            cur.execute(sql, tuple(params))
            row = cur.fetchone()
        return self._revision_or_none(row)

    def list_revisions(self, corpus_id: str) -> tuple[RevisionRecord, ...]:
        with self._pool.transaction() as cur:
            cur.execute(
                self._SELECT_REVISION
                + " WHERE corpus_id = %s ORDER BY created_at, revision_id",
                (corpus_id,),
            )
            rows = cur.fetchall()
        return tuple(self._revision_or_none(row) for row in rows)

    def transition_status(
        self,
        revision_id: str,
        expected: str,
        to: str,
        *,
        document_count: int | None = None,
        chunk_count: int | None = None,
        error_summary: str | None = None,
        now: str = "",
    ) -> RevisionRecord:
        """CAS 状态推进（expected 不匹配即失败；可选字段 None = 保留旧值）。

        注：``error_summary`` 仅在显式提供时写入（协议语义同上——服务层
        在 failed 推进时提供固定安全摘要，其余推进保留旧值）。
        """
        assignments = ["status = %s", "updated_at = %s"]
        params: list = [to, now or utc_now().isoformat()]
        if document_count is not None:
            assignments.append("document_count = %s")
            params.append(document_count)
        if chunk_count is not None:
            assignments.append("chunk_count = %s")
            params.append(chunk_count)
        if error_summary is not None:
            assignments.append("error_summary = %s")
            params.append(error_summary)
        params.extend([revision_id, expected])
        with self._pool.transaction() as cur:
            cur.execute(
                "UPDATE kb_revisions SET "
                + ", ".join(assignments)
                + " WHERE revision_id = %s AND status = %s",
                tuple(params),
            )
            if cur.rowcount != 1:
                raise CorpusIngestionError(
                    "revision 状态推进前置条件不满足，拒绝改写"
                )
            cur.execute(
                self._SELECT_REVISION + " WHERE revision_id = %s",
                (revision_id,),
            )
            row = cur.fetchone()
        updated = self._revision_or_none(row)
        assert updated is not None  # 同事务内刚更新成功，行必然存在
        return updated

    # ---- publication ---------------------------------------------------------

    def get_publication(self, corpus_id: str) -> PublicationRecord | None:
        with self._pool.transaction() as cur:
            cur.execute(
                """
                SELECT corpus_id, active_revision_id, published_at
                FROM kb_publications WHERE corpus_id = %s
                """,
                (corpus_id,),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return PublicationRecord(
            corpus_id=row[0],
            active_revision_id=row[1],
            published_at=row[2],
        )

    def publish(
        self, corpus_id: str, revision_id: str, now: str
    ) -> PublicationRecord:
        with self._pool.transaction() as cur:
            cur.execute(
                """
                INSERT INTO kb_publications
                    (corpus_id, active_revision_id, published_at)
                VALUES (%s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    active_revision_id = VALUES(active_revision_id),
                    published_at = VALUES(published_at)
                """,
                (corpus_id, revision_id, now),
            )
        return PublicationRecord(
            corpus_id=corpus_id,
            active_revision_id=revision_id,
            published_at=now,
        )

    def unpublish(self, corpus_id: str, expected_revision_id: str) -> None:
        """下架发布指针（B07-C17）：CAS 条件删除，非裸 DELETE。

        删除条件同时钉住 ``corpus_id`` 与 ``expected_revision_id``：
        指针不存在、或已被并发发布/重建切走时 rowcount 为 0，与内存版
        同一固定文案拒绝（不区分两种情况——避免暴露指针竞态细节）。
        revision 行与 collection 不动；判定为删除结果的唯一权威。
        """
        with self._pool.transaction() as cur:
            cur.execute(
                """
                DELETE FROM kb_publications
                WHERE corpus_id = %s AND active_revision_id = %s
                """,
                (corpus_id, expected_revision_id),
            )
            removed = cur.rowcount
        if removed != 1:
            raise CorpusIngestionError(
                "发布指针不存在或已切换，下架拒绝（expected 不匹配）"
            )

    # ---- 内部 -----------------------------------------------------------------

    _SELECT_REVISION = (
        "SELECT revision_id, corpus_id, status, source_manifest_hash, "
        "document_count, chunk_count, collection_name, error_summary, "
        "created_at, updated_at FROM kb_revisions"
    )

    @staticmethod
    def _revision_or_none(row: tuple | None) -> RevisionRecord | None:
        if row is None:
            return None
        return RevisionRecord(
            revision_id=row[0],
            corpus_id=row[1],
            status=row[2],
            source_manifest_hash=row[3],
            document_count=row[4],
            chunk_count=row[5],
            collection_name=row[6],
            error_summary=row[7],
            created_at=row[8],
            updated_at=row[9],
        )
