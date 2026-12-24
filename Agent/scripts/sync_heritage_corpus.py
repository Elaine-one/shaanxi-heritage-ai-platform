# -*- coding: utf-8 -*-
"""知识语料（RAG）运维命令：从 heritage_db 同步/重建独立知识索引。

Dry-run is the default. ``--apply`` is required to write MySQL or Chroma.
本命令**只做显式运维动作**：不参与服务启动，不被 Harness/工具调用，不自动
同步。

子命令：

- ``status``：只读体检——corpus / revisions / 发布指针 / 索引计数与健康；
- ``sync``：按当前发布指针与 heritage_db 现状决定动作（逐条列出）：
  * 清单 hash 命中当前发布 revision 且索引健康 → 无动作（幂等）；
  * 命中但索引缺失/计数不符 → 受控重建（下架 → 重建索引 → 重新发布）；
  * 命中未发布 revision → 切发布指针（必要时先重建）；
  * 新 hash（源内容或映射变更）→ create → validate → index → publish；
- ``unpublish``：下架（删除发布指针；revision 行与索引都不动）。

清单 hash 取决于 heritage_db 内容与许可声明（``DEFAULT_LICENSE``，首次授权
导入时的逐字文本）；任何一处变化都会产生新 hash 并走"新 revision"路径，
而不是重建——这是本系统"revision 不可变"的语义。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from Agent.observability.ops_log import record_ops_run
from Agent.infrastructure.local_environment import load_local_dev_environment
from Agent.infrastructure.persistence.composition import build_persistence_from_env
from Agent.infrastructure.persistence.kb_store import MySqlKnowledgeCorpusStore
from Agent.knowledge.ingestion.heritage_source import read_ro_db_config
from Agent.knowledge import (
    ChromaVectorIndex,
    CorpusIngestionService,
    LocalBgeEmbeddingProvider,
    assert_chroma_isolated,
    corpus_collection_name,
)
from Agent.knowledge.evaluation.evaluation import CorpusQualityEvaluator
from Agent.knowledge.ingestion.heritage_source import (
    MySqlHeritageCorpusSource,
    build_heritage_corpus_preview,
    open_read_only_heritage_connection,
)

#: 语料运维三键（与 dev_server 已发布知识库装配同源，缺任一即 fail-closed）。
CORPUS_ENV_KEYS = (
    "AGENT_DEV_PUBLISHED_CORPUS_ID",
    "AGENT_DEV_KNOWLEDGE_PERSIST_DIR",
    "AGENT_DEV_KNOWLEDGE_MODEL_PATH",
)

#: 首次授权导入使用的许可声明。清单字节含它，因此 hash 也含它；改动即产生
#: 新 hash（走新 revision，不重建旧索引）。
DEFAULT_LICENSE = "项目所有者授权：heritage_db 公开非遗资料用于本项目 canonical 知识检索。"

#: 库中不存在该 corpus 行时的默认元数据（既有行一律沿用原值，不改写）。
DEFAULT_CORPUS_TITLE = "陕西非遗公开资料"
DEFAULT_CORPUS_DESCRIPTION = "由 heritage_db 公开非遗项目资料受控导入的首版语料。"


def _corpus_config(env: dict[str, str]) -> dict[str, str]:
    values = {key: (env.get(key) or "").strip() for key in CORPUS_ENV_KEYS}
    missing = [key for key in CORPUS_ENV_KEYS if not values[key]]
    if missing:
        raise RuntimeError("知识库运维配置不完整，缺少：" + "、".join(missing))
    return values


def _persist_dir(config: dict[str, str]) -> Path:
    return Path(config["AGENT_DEV_KNOWLEDGE_PERSIST_DIR"]).expanduser().resolve()


def _chroma_client(persist_dir: Path):
    """唯一 Chroma 客户端建立入口；隔离校验先于任何客户端建立。

    本脚本全部 Chroma 直接访问（_index_count/_remove_index）都经此函数，
    在 import chromadb 与 PersistentClient 之前 fail-closed 校验，杜绝
    运维配置误指旧系统 Chroma 目录（含其子目录）时打开或删除旧库。
    """
    resolved = persist_dir.expanduser().resolve()
    assert_chroma_isolated(resolved)
    if not resolved.is_dir():
        return None
    import chromadb
    from chromadb.config import Settings

    return chromadb.PersistentClient(
        path=str(resolved),
        settings=Settings(anonymized_telemetry=False, allow_reset=False),
    )


def _index_count(persist_dir: Path, collection: str) -> int | None:
    """只读探测 collection 计数；目录或 collection 不存在返回 ``None``。

    刻意不使用 ``ChromaVectorIndex``（其构造是 get_or_create，会创建空
    collection）：体检与重建判定都必须零写入。
    """
    client = _chroma_client(persist_dir)
    if client is None:
        return None
    if collection not in {c.name for c in client.list_collections()}:
        return None
    return int(client.get_collection(name=collection).count())


def _remove_index(persist_dir: Path):
    """``index_remover``：(revision_id) → 按名删除该 revision 的 collection。"""

    def remove(revision_id: str) -> None:
        client = _chroma_client(persist_dir)
        if client is None:
            return
        name = corpus_collection_name(revision_id)
        if name in {c.name for c in client.list_collections()}:
            client.delete_collection(name=name)

    return remove


class _Context:
    def __init__(self, env: dict[str, str]) -> None:
        self.env = env
        self.config = _corpus_config(env)
        self.corpus_id = self.config["AGENT_DEV_PUBLISHED_CORPUS_ID"]
        self.model_path = self.config["AGENT_DEV_KNOWLEDGE_MODEL_PATH"]
        self.persist_dir = _persist_dir(self.config)
        # 隔离校验前移：持久化路径规范化之后、初始化任何持久化组件之前
        # fail-closed——错误配置下所有子命令（status/sync/unpublish/evaluate）
        # 在此拒绝，不会创建 revision、变更发布指针或建立 Chroma 客户端
        # （客户端入口 _chroma_client 另保留防御性校验）。
        assert_chroma_isolated(self.persist_dir)
        self.components = build_persistence_from_env(env)
        self.store = MySqlKnowledgeCorpusStore(self.components.pool)
        self.service = CorpusIngestionService(
            store=self.store,
            index_factory=lambda revision_id: ChromaVectorIndex(
                persist_dir=self.persist_dir,
                collection=corpus_collection_name(revision_id), create=True,
            ),
            index_remover=_remove_index(self.persist_dir),
        )

    def close(self) -> None:
        self.components.close()

    def health(self, revision) -> dict[str, object]:
        actual = _index_count(self.persist_dir, revision.collection_name)
        return {
            "collection": revision.collection_name,
            "expected_chunks": revision.chunk_count,
            "indexed_chunks": actual,
            "healthy": actual is not None and actual == revision.chunk_count,
        }

    def extract_preview(self, license_statement: str):
        ro = read_ro_db_config(self.env)
        source = MySqlHeritageCorpusSource(
            lambda: open_read_only_heritage_connection(**ro)
        )
        extraction = source.extract()
        return build_heritage_corpus_preview(
            self.corpus_id, extraction, license_statement=license_statement
        )


def _survey(context: _Context, license_statement: str) -> dict[str, object]:
    preview = context.extract_preview(license_statement)
    publication = context.store.get_publication(context.corpus_id)
    revisions = context.store.list_revisions(context.corpus_id)
    revision = context.store.find_revision_by_hash(
        context.corpus_id, preview.manifest_hash, exclude_failed=True
    )
    return {
        "corpus_id": context.corpus_id,
        "persist_dir": str(context.persist_dir),
        "source": {
            "rows": preview.row_count,
            "candidates": preview.candidate_count,
            "rejected": len(preview.rejected),
            "documents": preview.document_count,
            "chunks": preview.chunk_count,
            "manifest_hash": preview.manifest_hash,
        },
        "published_revision_id": (
            publication.active_revision_id if publication is not None else None
        ),
        "matched_revision": (
            None
            if revision is None
            else {
                "revision_id": revision.revision_id,
                "status": revision.status,
                "document_count": revision.document_count,
                "chunk_count": revision.chunk_count,
                **context.health(revision),
            }
        ),
        "revisions": [
            {
                "revision_id": r.revision_id,
                "status": r.status,
                "document_count": r.document_count,
                "chunk_count": r.chunk_count,
                "manifest_hash": r.source_manifest_hash,
            }
            for r in revisions
        ],
    }


def _decide(survey: dict[str, object]) -> str:
    matched = survey["matched_revision"]
    published = survey["published_revision_id"]
    if matched is None:
        return "import"
    if matched["status"] != "ready":
        return "blocked"
    if matched["revision_id"] == published:
        return "noop" if matched["healthy"] else "repair"
    return "publish" if matched["healthy"] else "publish-after-repair"


async def _execute(context: _Context, action: str, preview, revision) -> dict[str, object]:
    provider = LocalBgeEmbeddingProvider(context.model_path)
    try:
        if action == "noop":
            return {"action": "noop"}
        if action in {"repair", "publish-after-repair"}:
            publication = context.store.get_publication(context.corpus_id)
            if publication is not None and publication.active_revision_id == revision.revision_id:
                # ``reindex_ready_revision`` 拒绝重建当前发布 revision：
                # 必须先下架（指针删除），重建后再切回。
                context.service.unpublish_corpus(
                    context.corpus_id, expected_revision_id=revision.revision_id
                )
            await context.service.reindex_ready_revision(
                revision.revision_id,
                raw_manifest=preview.manifest_bytes,
                embedding_provider=provider,
            )
            context.service.publish_revision(context.corpus_id, revision.revision_id)
            return {"action": action, "revision_id": revision.revision_id}
        if action == "publish":
            context.service.publish_revision(context.corpus_id, revision.revision_id)
            return {"action": action, "revision_id": revision.revision_id}
        if action == "import":
            # create_revision 会 upsert corpus 行：沿用既有标题/描述，避免
            # 每次导入都改写 corpus 元数据（库不存在时才用默认值）。
            existing = context.store.get_corpus(context.corpus_id)
            record = context.service.create_revision(
                corpus_id=context.corpus_id,
                raw_manifest=preview.manifest_bytes,
                corpus_title=(
                    existing.title if existing is not None else DEFAULT_CORPUS_TITLE
                ),
                corpus_description=(
                    existing.description
                    if existing is not None
                    else DEFAULT_CORPUS_DESCRIPTION
                ),
            )
            context.service.validate_revision(
                record.revision_id, raw_manifest=preview.manifest_bytes
            )
            await context.service.index_revision(
                record.revision_id,
                raw_manifest=preview.manifest_bytes,
                embedding_provider=provider,
            )
            context.service.publish_revision(context.corpus_id, record.revision_id)
            return {"action": action, "revision_id": record.revision_id}
        raise RuntimeError(f"未知动作：{action}")
    finally:
        provider.close()


def _run_status(license_statement: str, log_dir: Path | None) -> int:
    env = load_local_dev_environment(maintenance=True)
    context = _Context(env)
    try:
        survey = _survey(context, license_statement)
        survey["action"] = _decide(survey)
        record_ops_run("corpus-status", survey, directory=log_dir)
        print(json.dumps(survey, ensure_ascii=False, indent=2))
        return 0
    finally:
        context.close()


def _run_sync(license_statement: str, apply: bool, log_dir: Path | None) -> int:
    env = load_local_dev_environment(maintenance=True)
    context = _Context(env)
    try:
        survey = _survey(context, license_statement)
        action = _decide(survey)
        if not apply:
            payload = {**survey, "action": action, "applied": False,
                       "message": "只读预览；添加 --apply 才会写 MySQL / Chroma"}
            record_ops_run("corpus-sync", payload, directory=log_dir)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0
        if action == "blocked":
            payload = {"action": "blocked", "applied": False,
                       "message": "命中 revision 状态非 ready，拒绝自动处理（需人工判定）",
                       **survey["matched_revision"]}
            record_ops_run("corpus-sync", payload, directory=log_dir)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 1
        preview = context.extract_preview(license_statement)
        revision = context.store.find_revision_by_hash(
            context.corpus_id, preview.manifest_hash, exclude_failed=True
        )
        result = asyncio.run(_execute(context, action, preview, revision))
        after = _survey(context, license_statement)
        payload = {**result, "applied": True, "after": after}
        record_ops_run("corpus-sync", payload, directory=log_dir)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    finally:
        context.close()


def _run_unpublish(apply: bool, log_dir: Path | None) -> int:
    env = load_local_dev_environment(maintenance=True)
    context = _Context(env)
    try:
        publication = context.store.get_publication(context.corpus_id)
        if publication is None:
            payload = {"applied": False, "message": "当前无发布指针，无需下架"}
            record_ops_run("corpus-unpublish", payload, directory=log_dir)
            print(json.dumps(payload, ensure_ascii=False))
            return 0
        if not apply:
            payload = {"applied": False,
                       "active_revision_id": publication.active_revision_id,
                       "message": "只读预览；添加 --apply 才会删除发布指针（revision 行与索引不动）"}
            record_ops_run("corpus-unpublish", payload, directory=log_dir)
            print(json.dumps(payload, ensure_ascii=False))
            return 0
        context.service.unpublish_corpus(
            context.corpus_id, expected_revision_id=publication.active_revision_id
        )
        payload = {"applied": True, "unpublished": publication.active_revision_id}
        record_ops_run("corpus-unpublish", payload, directory=log_dir)
        print(json.dumps(payload, ensure_ascii=False))
        return 0
    finally:
        context.close()


def _run_evaluate(revision_id: str | None, sample_queries, log_dir: Path | None) -> int:
    env = load_local_dev_environment(maintenance=True)
    context = _Context(env)
    try:
        publication = context.store.get_publication(context.corpus_id)
        target = revision_id or (
            publication.active_revision_id if publication is not None else None
        )
        if not target:
            raise RuntimeError(
                "当前没有发布指针；用 --revision 指定要评估的 revision"
            )
        provider = LocalBgeEmbeddingProvider(context.model_path)
        try:
            evaluator = CorpusQualityEvaluator(
                store=context.store,
                # 非创建性存在判定：只列 collection，不使用会创建集合的
                # 打开语义（否则评估缺失索引会顺手造出空索引，把
                # unavailable 误判成健康）。
                presence_checker=lambda rid: _index_count(
                    context.persist_dir, corpus_collection_name(rid),
                ) is not None,
                index_factory=lambda rid: ChromaVectorIndex(
                    persist_dir=context.persist_dir,
                    collection=corpus_collection_name(rid),
                ),
                embedding_provider=provider,
            )
            report = asyncio.run(
                evaluator.evaluate_revision(target, sample_queries=tuple(sample_queries))
            )
        finally:
            provider.close()
        payload = {
            "revision_id": report.revision_id, "corpus_id": report.corpus_id,
            "conclusion": report.conclusion, "findings": list(report.findings),
            "checked_at": report.checked_at,
        }
        record_ops_run("corpus-evaluate", payload, directory=log_dir)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        # 结论非 healthy 即非零退出：调用方（人或脚本）需要据此动作。
        return 0 if report.conclusion == "healthy" else 1
    finally:
        context.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="从 heritage_db 同步/重建 canonical 知识语料索引"
    )
    parser.add_argument("command", choices=("status", "sync", "unpublish", "evaluate"))
    parser.add_argument("--revision", default=None,
                        help="evaluate 的目标 revision（默认取当前发布指针）")
    parser.add_argument("--sample-query", action="append", default=[],
                        help="evaluate 的冒烟检索查询，可重复；留空则只核对元数据与索引计数")
    parser.add_argument("--apply", action="store_true",
                        help="执行写入；缺省为只读预览")
    parser.add_argument("--license", default=DEFAULT_LICENSE,
                        help="许可声明（逐字参与 manifest hash；默认取首次授权导入的文本）")
    parser.add_argument("--log-dir", default=None,
                        help="运维日志目录（默认 Agent/logs/ops）")
    args = parser.parse_args(argv)
    log_dir = Path(args.log_dir) if args.log_dir else None
    try:
        if args.command == "status":
            return _run_status(args.license, log_dir)
        if args.command == "sync":
            return _run_sync(args.license, args.apply, log_dir)
        if args.command == "unpublish":
            return _run_unpublish(args.apply, log_dir)
        return _run_evaluate(args.revision, args.sample_query, log_dir)
    except Exception as exc:
        print(f"知识库运维未完成：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
