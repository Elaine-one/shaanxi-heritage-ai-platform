# -*- coding: utf-8 -*-
"""只读索引溯源：嵌入模型文件哈希、维度、切块参数与语料内容校验和。

用途：在索引发布记录中固定“用了哪个模型、哪些文件、什么切块参数、索引
里到底是哪批内容”，便于复现与排查；不写索引、不写数据库、不修改模型。
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

from Agent.knowledge.ingestion.ingest import CHUNK_OVERLAP_CHARS, CHUNK_SIZE_CHARS

__all__ = [
    "EmbeddingModelProvenance",
    "IndexProvenance",
    "file_sha256",
    "embedding_model_provenance",
    "collection_content_checksum",
    "build_index_provenance",
]

_MODEL_FILES = (
    "config.json",
    "model.safetensors",
    "tokenizer.json",
    "tokenizer_config.json",
    "sentence_bert_config.json",
    "modules.json",
    "1_Pooling/config.json",
)


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _model_dimension(model_path: Path) -> int | None:
    try:
        payload = json.loads((model_path / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    for key in ("hidden_size", "dim", "embedding_dim", "projection_dim"):
        value = payload.get(key)
        if isinstance(value, int) and value > 0:
            return value
    return None


@dataclass(frozen=True)
class EmbeddingModelProvenance:
    path: str
    dimension: int | None
    files: Mapping[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "dimension": self.dimension,
                "files": dict(self.files)}


def embedding_model_provenance(model_path: str | Path,
                               *, dimension: int | None = None
                               ) -> EmbeddingModelProvenance:
    path = Path(model_path).expanduser().resolve()
    if not path.is_dir():
        raise ValueError(f"嵌入模型目录不存在: {path}")
    files = {
        name: file_sha256(path / name)
        for name in _MODEL_FILES if (path / name).is_file()
    }
    if not files:
        raise ValueError(f"嵌入模型目录没有可溯源文件: {path}")
    return EmbeddingModelProvenance(
        path=str(path), dimension=dimension or _model_dimension(path), files=files,
    )


@dataclass(frozen=True)
class IndexProvenance:
    collection: str
    chunk_count: int
    content_checksum: str
    chunk_size_chars: int
    chunk_overlap_chars: int
    collection_metadata: Mapping[str, Any] = field(default_factory=dict)
    embedding_model: EmbeddingModelProvenance | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "collection": self.collection,
            "chunk_count": self.chunk_count,
            "content_checksum": self.content_checksum,
            "chunk_size_chars": self.chunk_size_chars,
            "chunk_overlap_chars": self.chunk_overlap_chars,
            "collection_metadata": dict(self.collection_metadata),
            "embedding_model": (self.embedding_model.as_dict()
                                if self.embedding_model is not None else None),
        }


def collection_content_checksum(collection) -> str:
    """按 chunk_id 排序对 ids/documents/metadatas 做稳定 SHA-256。"""
    data = collection.get(include=["documents", "metadatas"])
    rows = []
    for chunk_id, document, metadata in zip(
            data.get("ids", ()), data.get("documents", ()), data.get("metadatas", ())):
        rows.append({
            "chunk_id": str(chunk_id),
            "document": str(document or ""),
            "metadata": metadata or {},
        })
    rows.sort(key=lambda item: item["chunk_id"])
    payload = json.dumps(rows, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_index_provenance(index, *, model_path: str | Path | None = None,
                           dimension: int | None = None) -> IndexProvenance:
    """从只读 Chroma index 对象生成溯源（不改变索引内容）。"""
    collection = getattr(index, "_collection", None)
    if collection is None:
        raise ValueError("索引对象不支持 provenance 读取")
    metadata = getattr(collection, "metadata", None) or {}
    return IndexProvenance(
        collection=str(getattr(index, "collection_name", "")),
        chunk_count=int(collection.count()),
        content_checksum=collection_content_checksum(collection),
        chunk_size_chars=CHUNK_SIZE_CHARS,
        chunk_overlap_chars=CHUNK_OVERLAP_CHARS,
        collection_metadata=dict(metadata),
        embedding_model=(embedding_model_provenance(model_path, dimension=dimension)
                         if model_path is not None else None),
    )
