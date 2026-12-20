# -*- coding: utf-8 -*-
"""基础数据私有快照包运维命令：冻结 / 校验 / 受控导入 / 语料重建 / 四向验证。

Dry-run is the default. ``--apply`` is required for every write action.
本命令**只做显式运维动作**：不参与服务启动，不被 Harness/工具调用，不自动
执行。所有写目标必须显式传入，并 fail-closed 拒绝受保护目标：

- 目标数据库不得为 ``heritage_db`` / ``heritage_agent_v1``（当前业务库与
  当前 agent 元数据库）；
- 语料重建的 Chroma 目录不得为当前发布索引（``canonical``）或旧系统存档
  （``legacy``）；
- ``ensure-schema`` / ``drop-schema`` 只接受含 ``test`` 的隔离 schema 名，
  使用 root 凭据（仅用于创建/清理测试 schema 及其表结构，绝不触碰现有
  schema 的数据/权限/账号）。

凭据来源：仓库根 ``.env``（``MYSQL_APP_PASSWORD`` / ``MYSQL_ROOT_PASSWORD``
/ ``NEO4J_PASSWORD``），进程环境变量优先；本命令绝不打印任何凭据值，也
不打印真实业务字段内容（输出仅含计数、路径、hash 前缀与 ID）。

子命令：

- ``snapshot``        只读导出 pack（业务表白名单列 + 被引用媒体）；
- ``validate``        校验 pack 目录（schema/白名单/媒体/hash 全量复核）；
- ``import``          受控导入 pack 到显式隔离目标库（空表或幂等一致）；
- ``rebuild-corpus``  由 pack 在隔离 kb 库 + 隔离 Chroma 建 revision 并发布；
- ``verify``          四向一致性验证（pack ↔ MySQL ↔ Chroma ↔ Neo4j）；
- ``publish``         把发布指针切回指定 ready revision（回滚语义）；
- ``list-revisions``  列出 corpus revisions 与当前发布指针；
- ``ensure-schema``   创建隔离测试 schema（root；复制表结构，不复制数据）；
- ``drop-schema``     删除本命令创建的隔离测试 schema（root；含 test 名）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from dotenv import dotenv_values

from Agent.core.contracts import utc_now
from Agent.knowledge.base_data_pack import (
    PACK_KIND_RAW_SNAPSHOT,
    PROTECTED_DATABASES,
    BaseDataPackError,
    CorpusIndexState,
    ImportPlan,
    apply_import,
    build_corpus_preview,
    export_snapshot,
    fetch_snapshot_rows,
    load_pack,
    plan_media_restore,
    apply_media_restore,
    plan_import,
    validate_pack_dir,
    verify_four_way,
)
from Agent.knowledge.heritage_source import open_read_only_heritage_connection
from Agent.scripts.ops_log import record_ops_run

COMMAND = "base-data-pack"

REPO_ROOT = Path(__file__).resolve().parents[2]
AGENT_ROOT = Path(__file__).resolve().parents[1]

#: 语料重建默认许可声明（与首次授权导入逐字一致；变更即产生新 hash）。
DEFAULT_LICENSE = "项目所有者授权：heritage_db 公开非遗资料用于本项目 canonical 知识检索。"
DEFAULT_CORPUS_TITLE = "陕西非遗公开资料"
DEFAULT_CORPUS_DESCRIPTION = "由 heritage_db 公开非遗项目资料受控导入的首版语料。"

#: fail-closed：语料重建拒绝的 Chroma 目录（当前发布索引与旧系统存档）。
_FORBIDDEN_CHROMA_DIRS = (
    AGENT_ROOT / "data" / "knowledge" / "canonical",
    AGENT_ROOT / "data" / "legacy" / "chromadb",
)

#: 隔离 schema 名词法：小写下划线 + 必须含 ``test``（拒绝非测试目标）。
_ISOLATED_SCHEMA_PATTERN = re.compile(r"^[a-z0-9_]{3,63}$")


# ---- 凭据与连接（绝不打印凭据值） -------------------------------------------


def _load_repo_env() -> dict[str, str]:
    """仓库根 .env + 进程环境（进程优先）；仅用于显式维护动作。"""
    # 进程环境优先；.env 只补充未设置项，允许运维用临时只读/隔离凭据覆盖。
    values = {str(k): str(v) for k, v in os.environ.items()}
    for key, value in dotenv_values(REPO_ROOT / ".env").items():
        if value is not None and key not in values:
            values[str(key)] = str(value)
    return values


def _app_credentials(env: dict[str, str], host: str, port: int, user_arg: str | None,
                     database: str) -> dict[str, object]:
    password = env.get("MYSQL_APP_PASSWORD", "")
    if not password:
        raise BaseDataPackError("缺少 MYSQL_APP_PASSWORD（仓库根 .env）")
    user = user_arg or env.get("MYSQL_APP_USER", "") or "heritage"
    return {"host": host, "port": port, "user": user, "password": password, "database": database}


def _readonly_connect(credentials: dict) -> object:
    """打开 session 级只读连接（服务器强制；任何写入/DDL 均失败）。"""
    return open_read_only_heritage_connection(
        host=str(credentials["host"]),
        port=int(credentials["port"]),  # type: ignore[arg-type]
        user=str(credentials["user"]),
        password=str(credentials["password"]),
        database=str(credentials["database"]),
    )


def _write_connect(credentials: dict) -> object:
    """打开受控写连接（仅显式 --apply 的隔离目标使用）。"""
    import pymysql

    return pymysql.connect(
        host=str(credentials["host"]),
        port=int(credentials["port"]),
        user=str(credentials["user"]),
        password=str(credentials["password"]),
        database=str(credentials["database"]),
        charset="utf8mb4",
        autocommit=False,
        connect_timeout=10,
    )


def _root_connect(env: dict[str, str]) -> object:
    """root 连接（仅 ensure/drop 隔离测试 schema；凭据来自仓库根 .env）。"""
    import pymysql

    password = env.get("MYSQL_ROOT_PASSWORD", "")
    if not password:
        raise BaseDataPackError("缺少 MYSQL_ROOT_PASSWORD（仓库根 .env）")
    return pymysql.connect(
        host="127.0.0.1", port=3307, user="root", password=password,
        charset="utf8mb4", autocommit=False, connect_timeout=10,
    )


# ---- fail-closed 目标校验 ----------------------------------------------------


def _reject_protected_database(name: str, *, role: str) -> None:
    if name in PROTECTED_DATABASES:
        raise BaseDataPackError(f"目标 {role} 受保护，拒绝操作: {name}")
    if not _ISOLATED_SCHEMA_PATTERN.fullmatch(name or ""):
        raise BaseDataPackError(f"目标 {role} 名词法非法: {name[:32]!r}")


def _reject_test_only_schema(name: str, *, role: str) -> None:
    _reject_protected_database(name, role=role)
    if "test" not in name:
        raise BaseDataPackError(
            f"目标 {role} 必须是隔离测试 schema（名称须含 'test'）: {name}"
        )


def _validate_chroma_dir(persist_dir: Path) -> Path:
    resolved = Path(persist_dir).expanduser().resolve()
    for forbidden in _FORBIDDEN_CHROMA_DIRS:
        if resolved == forbidden or forbidden in resolved.parents or resolved in forbidden.parents:
            raise BaseDataPackError(f"Chroma 目录为受保护索引，拒绝操作: {forbidden.name}")
    return resolved


def _validate_isolated_chroma_dir(persist_dir: Path) -> Path:
    """语料重建目标目录：除禁写索引外，还必须含 ``test``（隔离测试目录）。"""
    resolved = _validate_chroma_dir(persist_dir)
    if "test" not in resolved.name:
        raise BaseDataPackError(
            f"语料重建 Chroma 目录必须是隔离测试目录（名称须含 'test'）: {resolved.name}"
        )
    return resolved


# ---- 只读观测收集（verify / list-revisions） ---------------------------------


def _collect_kb_state(components, corpus_id: str, persist_dir: Path) -> CorpusIndexState:
    """收集 kb 元数据与索引只读观测（绝不创建 collection）。"""
    from Agent.scripts.sync_heritage_corpus import _index_count, _chroma_client

    store = components["store"]
    publication = store.get_publication(corpus_id)
    if publication is None:
        return CorpusIndexState(
            publication_revision_id=None, revision_status=None, manifest_hash=None,
            chunk_count=None, collection_name=None, index_exists=False,
            index_chunk_count=None, index_doc_ids=(),
        )
    revision = store.get_revision(publication.active_revision_id)
    count = _index_count(persist_dir, revision.collection_name)
    doc_ids: tuple[str, ...] = ()
    if count is not None:
        client = _chroma_client(persist_dir)
        if client is not None and revision.collection_name in {
            c.name for c in client.list_collections()
        }:
            collection = client.get_collection(name=revision.collection_name)
            data = collection.get(include=["metadatas"], limit=max(count, 1))
            doc_ids = tuple(sorted({
                str((meta or {}).get("doc_id"))
                for meta in (data.get("metadatas") or [])
                if (meta or {}).get("doc_id")
            }))
    return CorpusIndexState(
        publication_revision_id=publication.active_revision_id,
        revision_status=revision.status,
        manifest_hash=revision.source_manifest_hash,
        chunk_count=revision.chunk_count,
        collection_name=revision.collection_name,
        index_exists=count is not None,
        index_chunk_count=count,
        index_doc_ids=doc_ids,
    )


def _collect_graph_rows(driver) -> tuple[dict, ...] | None:
    """只读读取 Neo4j Heritage 节点（id + GRAPH_FIELDS 属性）。"""
    from Agent.knowledge.base_data_pack import GRAPH_FIELDS

    fields = ", ".join(f"h.{name} AS {name}" for name in GRAPH_FIELDS)
    query = (
        f"MATCH (h:Heritage) RETURN h.id AS id, {fields} "
        "ORDER BY h.id ASC"
    )
    rows: list[dict] = []
    with driver.session(default_access_mode="READ") as session:
        for record in session.run(query):
            rows.append({name: record.get(name) for name in ("id", *GRAPH_FIELDS)})
    return tuple(rows)


def _read_graph_state_hash(driver) -> str | None:
    from Agent.infrastructure.knowledge_graph.sync_state import GraphSyncState

    try:
        return GraphSyncState(driver).read().data_hash
    except Exception:
        return None


# ---- 语料重建（隔离 kb 库 + 隔离 Chroma） -------------------------------------


def _build_corpus_components(env: dict[str, str], kb_database: str, chroma_dir: Path,
                             model_path: Path, db_user: str | None):
    """隔离语料组件装配（直接构造 PersistenceConfig；库/目录已 fail-closed 校验）。"""
    from Agent.infrastructure.persistence.connection import PersistenceConnectionPool
    from Agent.infrastructure.persistence.config import PersistenceConfig
    from Agent.infrastructure.persistence.kb_store import MySqlKnowledgeCorpusStore
    from Agent.knowledge import ChromaVectorIndex, CorpusIngestionService, corpus_collection_name

    password = env.get("MYSQL_APP_PASSWORD", "")
    if not password:
        raise BaseDataPackError("缺少 MYSQL_APP_PASSWORD（仓库根 .env）")
    user = db_user or env.get("MYSQL_APP_USER", "") or "heritage"
    config = PersistenceConfig(
        host="127.0.0.1", port=3307, database=kb_database, user=user,
        password=password, pool_size=2,
    )
    pool = PersistenceConnectionPool(config)
    store = MySqlKnowledgeCorpusStore(pool)

    def index_factory(revision_id: str) -> ChromaVectorIndex:
        return ChromaVectorIndex(
            persist_dir=chroma_dir,
            collection=corpus_collection_name(revision_id),
            create=True,
        )

    def index_remover(revision_id: str) -> None:
        from Agent.scripts.sync_heritage_corpus import _chroma_client
        from Agent.knowledge import corpus_collection_name as _ccn

        client = _chroma_client(chroma_dir)
        if client is None:
            return
        name = _ccn(revision_id)
        if name in {c.name for c in client.list_collections()}:
            client.delete_collection(name=name)

    service = CorpusIngestionService(
        store=store, index_factory=index_factory, index_remover=index_remover
    )
    return {"pool": pool, "store": store, "service": service}


# ---- 子命令实现 --------------------------------------------------------------


def _run_snapshot(args) -> int:
    env = _load_repo_env()
    credentials = _app_credentials(
        env, args.db_host, args.db_port, args.db_user, args.db_name,
    )
    connection = _readonly_connect(credentials)
    try:
        export = export_snapshot(
            connection,
            Path(args.media_root),
            Path(args.output),
            pack_version=args.pack_version,
            source={
                "database": args.db_name,
                "table": "heritage_api_heritage",
                "export_method": f"{COMMAND} snapshot",
            },
            created_at=utc_now().isoformat(),
            apply=args.apply,
        )
    finally:
        connection.close()
    payload = {
        "command": "snapshot",
        "applied": bool(args.apply),
        "output_dir": str(Path(args.output)),
        "pack_kind": PACK_KIND_RAW_SNAPSHOT,
        "pack_version": args.pack_version,
        "counts": export.manifest.counts,
        "content_hash": export.manifest.content_hash,
        "content_hash_algorithm": export.manifest.content_hash_algorithm,
        "media_files": len(export.media_files),
        "projects_bytes": len(export.projects_bytes),
    }
    record_ops_run(COMMAND, payload, directory=Path(args.log_dir) if args.log_dir else None)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _run_restore_media(args) -> int:
    plan = plan_media_restore(
        Path(args.pack_dir), Path(args.target_media_dir),
    )
    payload = {
        "command": "restore-media",
        "applied": False,
        "pack_dir": str(plan.pack_dir),
        "target_media_dir": str(plan.target_media_dir),
        "to_copy": len(plan.to_copy),
        "identical": len(plan.identical),
        "conflicts": len(plan.conflicts),
        "conflict_paths": list(plan.conflicts[:20]),
    }
    if args.apply:
        if plan.conflicts:
            raise BaseDataPackError(
                "媒体恢复目标存在不同内容文件（拒绝覆盖）；请改用干净目标目录"
            )
        payload.update(apply_media_restore(plan))
        payload["applied"] = True
    else:
        payload["message"] = "只读预览；添加 --apply 才会复制缺失媒体（不覆盖已有文件）"
    record_ops_run(COMMAND, payload, directory=Path(args.log_dir) if args.log_dir else None)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if not plan.conflicts else 1


def _run_validate(args) -> int:
    report = validate_pack_dir(Path(args.pack_dir))
    payload = {
        "command": "validate",
        "pack_dir": str(Path(args.pack_dir)),
        "ok": report.ok,
        "project_count": report.project_count,
        "media_count": report.media_count,
        "errors": list(report.errors),
    }
    record_ops_run(COMMAND, payload, directory=Path(args.log_dir) if args.log_dir else None)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if report.ok else 1


def _fetch_target_rows(connection) -> list[dict]:
    return fetch_snapshot_rows(connection)


def _run_import(args) -> int:
    env = _load_repo_env()
    target = args.target_database
    _reject_protected_database(target, role="目标数据库")
    pack = load_pack(Path(args.pack_dir))
    credentials = _app_credentials(env, args.db_host, args.db_port, args.db_user, target)
    connection = _write_connect(credentials)
    try:
        existing = _fetch_target_rows(connection)
        plan = plan_import(pack, existing, target_database=target)
        if not args.apply:
            payload = _import_payload(pack, plan, applied=False)
            record_ops_run(COMMAND, payload, directory=Path(args.log_dir) if args.log_dir else None)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if plan.executable else 1
        if not plan.executable:
            raise BaseDataPackError("导入计划不可执行（存在冲突），拒绝写入")
        result = apply_import(connection, plan)
        after = _fetch_target_rows(connection)
        post_conflicts = plan_import(pack, after, target_database=target)
        payload = _import_payload(pack, plan, applied=True)
        payload["inserted"] = result["inserted"]
        payload["post_import_idempotent"] = post_conflicts.executable
        record_ops_run(COMMAND, payload, directory=Path(args.log_dir) if args.log_dir else None)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if post_conflicts.executable else 1
    finally:
        connection.close()


def _import_payload(pack, plan: ImportPlan, *, applied: bool) -> dict:
    return {
        "command": "import",
        "applied": applied,
        "pack_dir": str(Path(pack.pack_dir)),
        "pack_content_hash": pack.manifest.content_hash[:12] + "…",
        "target_database": plan.target_database,
        "table": plan.table,
        "mode": plan.mode,
        "planned_inserts": len(plan.inserts),
        "conflicts": list(plan.conflicts[:20]),
        "conflict_count": len(plan.conflicts),
        "executable": plan.executable,
    }


def _run_rebuild_corpus(args) -> int:
    env = _load_repo_env()
    kb_database = args.kb_database
    _reject_protected_database(kb_database, role="kb 元数据库")
    chroma_dir = _validate_isolated_chroma_dir(Path(args.chroma_dir))
    pack = load_pack(Path(args.pack_dir))
    preview = build_corpus_preview(pack, args.corpus_id, license_statement=args.license)
    if preview.manifest_bytes is None:
        raise BaseDataPackError("许可占位口径不产出清单字节（拒绝重建）")
    if not args.apply:
        # dry-run：零副作用预览（不建 revision、不建索引、不发布）。
        payload = {
            "command": "rebuild-corpus",
            "applied": False,
            "pack_dir": str(Path(args.pack_dir)),
            "pack_content_hash": pack.manifest.content_hash[:12] + "…",
            "kb_database": kb_database,
            "chroma_dir": str(chroma_dir),
            "corpus_id": args.corpus_id,
            "manifest_hash": preview.manifest_hash,
            "document_count": preview.document_count,
            "chunk_count": preview.chunk_count,
            "revision_id": None,
            "revision_status": None,
            "message": "只读预览；添加 --apply 才会创建 revision/索引并发布",
        }
        record_ops_run(COMMAND, payload, directory=Path(args.log_dir) if args.log_dir else None)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    components = _build_corpus_components(env, kb_database, chroma_dir,
                                          Path(args.model_path), args.db_user)
    service = components["service"]
    store = components["store"]
    provider = None
    try:
        existing = store.get_corpus(args.corpus_id)
        # create_revision 幂等：同 corpus 同清单 hash 命中既有非 failed revision。
        record = service.create_revision(
            corpus_id=args.corpus_id,
            raw_manifest=preview.manifest_bytes,
            corpus_title=existing.title if existing is not None else DEFAULT_CORPUS_TITLE,
            corpus_description=(
                existing.description if existing is not None else DEFAULT_CORPUS_DESCRIPTION
            ),
        )
        revision_id = record.revision_id
        if record.status == "draft":
            service.validate_revision(revision_id, raw_manifest=preview.manifest_bytes)
        revision = store.get_revision(revision_id)
        if revision.status in {"draft", "validated"}:
            from Agent.knowledge import LocalBgeEmbeddingProvider

            provider = LocalBgeEmbeddingProvider(Path(args.model_path))
            try:
                import asyncio as _asyncio

                _asyncio.run(service.index_revision(
                    revision_id,
                    raw_manifest=preview.manifest_bytes,
                    embedding_provider=provider,
                ))
            finally:
                provider.close()
                provider = None
        # 幂等发布（仅 ready 可发布；重复发布为指针 upsert，不改建/索引）。
        service.publish_revision(args.corpus_id, revision_id)
        revision = store.get_revision(revision_id)
    finally:
        if provider is not None:
            provider.close()
        components["pool"].close()
    payload = {
        "command": "rebuild-corpus",
        "applied": True,
        "pack_dir": str(Path(args.pack_dir)),
        "pack_content_hash": pack.manifest.content_hash[:12] + "…",
        "kb_database": kb_database,
        "chroma_dir": str(chroma_dir),
        "corpus_id": args.corpus_id,
        "manifest_hash": preview.manifest_hash,
        "document_count": preview.document_count,
        "chunk_count": preview.chunk_count,
        "revision_id": revision.revision_id,
        "revision_status": revision.status,
    }
    record_ops_run(COMMAND, payload, directory=Path(args.log_dir) if args.log_dir else None)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if revision.status == "ready" else 1


def _run_verify(args) -> int:
    env = _load_repo_env()
    pack = load_pack(Path(args.pack_dir))
    target = args.target_database
    _reject_protected_database(target, role="目标数据库")
    kb_database = args.kb_database
    _reject_protected_database(kb_database, role="kb 元数据库")
    chroma_dir = _validate_chroma_dir(Path(args.chroma_dir))

    preview = build_corpus_preview(pack, args.corpus_id, license_statement=args.license)

    credentials = _app_credentials(env, args.db_host, args.db_port, args.db_user, target)
    connection = _readonly_connect(credentials)
    try:
        mysql_rows = _fetch_target_rows(connection)
    finally:
        connection.close()

    kb_pool = None
    try:
        components = _build_corpus_components(env, kb_database, chroma_dir,
                                              Path(args.model_path), args.db_user)
        kb_pool = components["pool"]
        corpus_state = _collect_kb_state(components, args.corpus_id, chroma_dir)
    finally:
        if kb_pool is not None:
            kb_pool.close()

    graph_rows = None
    stored_fingerprint = None
    driver = None
    if args.neo4j_uri:
        from neo4j import GraphDatabase

        password = env.get("NEO4J_PASSWORD", "")
        if not password:
            raise BaseDataPackError("缺少 NEO4J_PASSWORD（仓库根 .env）")
        driver = GraphDatabase.driver(args.neo4j_uri, auth=(args.neo4j_user, password))
        try:
            driver.verify_connectivity()
            graph_rows = _collect_graph_rows(driver)
            stored_fingerprint = _read_graph_state_hash(driver)
        finally:
            driver.close()
    else:
        graph_rows = None

    if graph_rows is not None:
        from Agent.infrastructure.knowledge_graph.near_relations import source_fingerprint

        expected_fingerprint = source_fingerprint(
            [{**{field: row.get(field) for field in (
                "name", "pinyin_name", "level", "category", "region", "batch",
                "description", "history", "features", "value", "status",
                "protection_measures", "inheritors", "related_works", "latitude",
                "longitude", "main_image_url", "gallery_image_urls",
            )}, "id": row["id"]} for row in pack.projects]
        )
    else:
        expected_fingerprint = None

    report = verify_four_way(
        pack,
        mysql_rows=mysql_rows,
        graph_rows=graph_rows,
        corpus_state=corpus_state,
        expected_manifest_hash=preview.manifest_hash,
        expected_doc_ids=preview.doc_ids,
        expected_chunk_count=preview.chunk_count,
        expected_graph_fingerprint=expected_fingerprint,
        stored_graph_fingerprint=stored_fingerprint,
    )
    payload = {
        "command": "verify",
        "pack_dir": str(Path(args.pack_dir)),
        "pack_content_hash": pack.manifest.content_hash[:12] + "…",
        "target_database": target,
        "kb_database": kb_database,
        "chroma_dir": str(chroma_dir),
        "corpus_id": args.corpus_id,
        "neo4j_checked": args.neo4j_uri or None,
        **report.summary(),
    }
    record_ops_run(COMMAND, payload, directory=Path(args.log_dir) if args.log_dir else None)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if report.ok else 1


def _run_publish(args) -> int:
    env = _load_repo_env()
    kb_database = args.kb_database
    _reject_protected_database(kb_database, role="kb 元数据库")
    components = _build_corpus_components(env, kb_database, Path(args.chroma_dir),
                                          Path(args.model_path), args.db_user)
    try:
        store = components["store"]
        service = components["service"]
        revision = store.get_revision(args.revision_id)
        if revision is None or revision.corpus_id != args.corpus_id:
            raise BaseDataPackError("revision 不存在或不属于指定 corpus")
        current = store.get_publication(args.corpus_id)
        payload = {
            "command": "publish",
            "applied": bool(args.apply),
            "kb_database": kb_database,
            "corpus_id": args.corpus_id,
            "target_revision_id": revision.revision_id,
            "target_status": revision.status,
            "current_active_revision_id": (
                current.active_revision_id if current is not None else None
            ),
        }
        if not args.apply:
            payload["message"] = "只读预览；添加 --apply 才会切换发布指针"
            record_ops_run(COMMAND, payload, directory=Path(args.log_dir) if args.log_dir else None)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if revision.status == "ready" else 1
        after = service.publish_revision(args.corpus_id, revision.revision_id)
        payload.update({
            "applied": True,
            "active_revision_id": after.active_revision_id,
            "published_at": after.published_at,
        })
        record_ops_run(COMMAND, payload, directory=Path(args.log_dir) if args.log_dir else None)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    finally:
        components["pool"].close()


def _run_list_revisions(args) -> int:
    env = _load_repo_env()
    kb_database = args.kb_database
    _reject_protected_database(kb_database, role="kb 元数据库")
    components = _build_corpus_components(env, kb_database, Path(args.chroma_dir),
                                          Path(args.model_path), args.db_user)
    try:
        store = components["store"]
        revisions = store.list_revisions(args.corpus_id)
        publication = store.get_publication(args.corpus_id)
        payload = {
            "command": "list-revisions",
            "kb_database": kb_database,
            "corpus_id": args.corpus_id,
            "active_revision_id": (
                publication.active_revision_id if publication is not None else None
            ),
            "revisions": [
                {
                    "revision_id": r.revision_id,
                    "status": r.status,
                    "manifest_hash": (r.source_manifest_hash or "")[:12] + "…",
                    "document_count": r.document_count,
                    "chunk_count": r.chunk_count,
                }
                for r in revisions
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    finally:
        components["pool"].close()


_KB_TABLES = ("kb_corpora", "kb_revisions", "kb_publications")


def _run_ensure_schema(args) -> int:
    env = _load_repo_env()
    schema = args.schema_name
    _reject_test_only_schema(schema, role="测试 schema")
    plan_tables = (
        ["heritage_api_heritage"] if args.kind == "source" else list(_KB_TABLES)
    )
    payload = {
        "command": "ensure-schema",
        "applied": bool(args.apply),
        "schema": schema,
        "kind": args.kind,
        "tables": plan_tables,
        "grant_user": args.grant_user or None,
    }
    if not args.apply:
        payload["message"] = "只读预览；添加 --apply 才会创建 schema/表/授权"
        record_ops_run(COMMAND, payload, directory=Path(args.log_dir) if args.log_dir else None)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    connection = _root_connect(env)
    try:
        with connection.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{schema}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
            if args.kind == "source":
                cur.execute(
                    f"CREATE TABLE IF NOT EXISTS `{schema}`.`heritage_api_heritage` "
                    f"LIKE `{args.source_template_database}`.`heritage_api_heritage`"
                )
            else:
                for table in _KB_TABLES:
                    cur.execute(
                        f"CREATE TABLE IF NOT EXISTS `{schema}`.`{table}` "
                        f"LIKE `{args.kb_template_database}`.`{table}`"
                    )
            if args.grant_user:
                # GRANT 目标不支持占位符；仅接受受限词法的用户名（字面量拼接）。
                grant_user = str(args.grant_user)
                if not re.fullmatch(r"[A-Za-z0-9_.@%' -]{1,64}", grant_user):
                    raise BaseDataPackError(f"grant 用户词法非法: {grant_user[:32]!r}")
                cur.execute(f"GRANT ALL PRIVILEGES ON `{schema}`.* TO {grant_user}")
        connection.commit()
    finally:
        connection.close()
    record_ops_run(COMMAND, payload, directory=Path(args.log_dir) if args.log_dir else None)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _run_drop_schema(args) -> int:
    env = _load_repo_env()
    schema = args.schema_name
    _reject_test_only_schema(schema, role="测试 schema")
    payload = {
        "command": "drop-schema",
        "applied": bool(args.apply),
        "schema": schema,
    }
    if args.apply:
        connection = _root_connect(env)
        try:
            with connection.cursor() as cur:
                cur.execute(f"DROP DATABASE IF EXISTS `{schema}`")
            connection.commit()
        finally:
            connection.close()
    else:
        payload["message"] = "只读预览；添加 --apply 才会删除 schema"
    record_ops_run(COMMAND, payload, directory=Path(args.log_dir) if args.log_dir else None)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


# ---- 参数解析 ----------------------------------------------------------------


def _add_db_args(parser) -> None:
    parser.add_argument("--db-host", default="127.0.0.1")
    parser.add_argument("--db-port", type=int, default=3307)
    parser.add_argument("--db-user", default=None,
                        help="覆盖 app 用户（默认取 MYSQL_APP_USER 或 heritage）")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="基础数据私有快照包：冻结/校验/受控导入/语料重建/四向验证"
    )
    parser.add_argument("--log-dir", default=None, help="运维日志目录（默认 Agent/logs/ops）")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p = sub.add_parser("snapshot", help="只读导出 pack（默认 dry-run）")
    _add_db_args(p)
    p.add_argument("--db-name", default="heritage_db")
    p.add_argument("--media-root", default=str(REPO_ROOT / "backend"),
                   help="媒体根目录（含 media/ 的父目录；pack 内路径 media/... 相对该基准解析）")
    p.add_argument("--output", required=True, help="pack 输出目录（显式指定）")
    p.add_argument("--pack-version", default="raw-v0")
    p.add_argument("--apply", action="store_true", help="写盘；缺省为只读预览")

    p = sub.add_parser("validate", help="校验 pack 目录（只读）")
    p.add_argument("--pack-dir", required=True)

    p = sub.add_parser("restore-media", help="恢复 pack 媒体到显式目标 media 目录（默认 dry-run）")
    p.add_argument("--pack-dir", required=True)
    p.add_argument("--target-media-dir", required=True,
                   help="目标 media 目录（如 <部署目录>/backend/media）；不覆盖不同内容")
    p.add_argument("--apply", action="store_true", help="复制缺失文件；缺省为只读预览")

    p = sub.add_parser("import", help="受控导入 pack 到显式隔离目标库（默认 dry-run）")
    p.add_argument("--pack-dir", required=True)
    _add_db_args(p)
    p.add_argument("--target-database", required=True)
    p.add_argument("--apply", action="store_true", help="写目标库；缺省为只读预览")

    p = sub.add_parser("rebuild-corpus", help="隔离 kb 库 + 隔离 Chroma 语料重建（默认 dry-run）")
    p.add_argument("--pack-dir", required=True)
    _add_db_args(p)
    p.add_argument("--kb-database", required=True)
    p.add_argument("--chroma-dir", required=True)
    p.add_argument("--corpus-id", required=True)
    p.add_argument("--model-path", default=str(AGENT_ROOT / "data" / "models" / "bge-small-zh"))
    p.add_argument("--license", default=DEFAULT_LICENSE)
    p.add_argument("--apply", action="store_true", help="嵌入索引并发布；缺省为预览")

    p = sub.add_parser("verify", help="四向一致性验证（只读）")
    p.add_argument("--pack-dir", required=True)
    _add_db_args(p)
    p.add_argument("--target-database", required=True)
    p.add_argument("--kb-database", required=True)
    p.add_argument("--chroma-dir", required=True)
    p.add_argument("--corpus-id", required=True)
    p.add_argument("--model-path", default=str(AGENT_ROOT / "data" / "models" / "bge-small-zh"))
    p.add_argument("--license", default=DEFAULT_LICENSE)
    p.add_argument("--neo4j-uri", default=None,
                   help="Neo4j bolt URI（缺省跳过图谱向，报告注明 skipped）")
    p.add_argument("--neo4j-user", default="neo4j")

    p = sub.add_parser("publish", help="切换发布指针到指定 ready revision（回滚语义）")
    p.add_argument("--kb-database", required=True)
    p.add_argument("--chroma-dir", required=True,
                   help="隔离 Chroma 目录（组件装配需要；本命令不写索引）")
    p.add_argument("--corpus-id", required=True)
    p.add_argument("--revision-id", required=True)
    _add_db_args(p)
    p.add_argument("--model-path", default=str(AGENT_ROOT / "data" / "models" / "bge-small-zh"))
    p.add_argument("--apply", action="store_true", help="切换指针；缺省为只读预览")

    p = sub.add_parser("list-revisions", help="列出 corpus revisions 与发布指针（只读）")
    p.add_argument("--kb-database", required=True)
    p.add_argument("--chroma-dir", required=True)
    p.add_argument("--corpus-id", required=True)
    _add_db_args(p)
    p.add_argument("--model-path", default=str(AGENT_ROOT / "data" / "models" / "bge-small-zh"))

    p = sub.add_parser("ensure-schema", help="创建隔离测试 schema（root；复制表结构）")
    p.add_argument("--schema-name", required=True)
    p.add_argument("--kind", choices=("source", "kb"), required=True)
    p.add_argument("--source-template-database", default="heritage_db")
    p.add_argument("--kb-template-database", default="heritage_agent_v1")
    p.add_argument("--grant-user", default="'heritage'@'%'",
                   help="GRANT 目标（完整带引号定义，如 'heritage'@'%%'）；空串跳过授权")
    p.add_argument("--apply", action="store_true", help="创建；缺省为只读预览")

    p = sub.add_parser("drop-schema", help="删除隔离测试 schema（root；须含 test 名）")
    p.add_argument("--schema-name", required=True)
    p.add_argument("--apply", action="store_true", help="删除；缺省为只读预览")

    args = parser.parse_args(argv)
    args.log_dir = None if getattr(args, "log_dir", None) is None else args.log_dir
    try:
        handler = {
            "snapshot": _run_snapshot,
            "validate": _run_validate,
            "restore-media": _run_restore_media,
            "import": _run_import,
            "rebuild-corpus": _run_rebuild_corpus,
            "verify": _run_verify,
            "publish": _run_publish,
            "list-revisions": _run_list_revisions,
            "ensure-schema": _run_ensure_schema,
            "drop-schema": _run_drop_schema,
        }[args.subcommand]
        return handler(args)
    except BaseDataPackError as exc:
        print(f"基础数据包操作被拒绝：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"基础数据包操作未完成：{type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
