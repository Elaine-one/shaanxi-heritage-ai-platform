# -*- coding: utf-8 -*-
"""知识语料导入清单：严格 schema、预检与确定性切块。

导入清单为 JSONL 本地文件（每行一个文档对象，UTF-8，无 BOM 时按 UTF-8
严格解码）。本模块是**纯函数层**：只解析、校验与规划 chunk，零 I/O 副作
用（不建索引、不写库、不留半成品）；副作用全部由 ``Agent.knowledge.ingestion.ingestion``
状态机服务承担。

严格性边界（fail-closed）：

- 行 schema ``extra="forbid"``：未知键拒绝（不接受任意对象/未验证 metadata）；
- ``metadata`` 白名单键为 heritage_id、catalog_digest（str，受限字符集——拒绝路径分隔
  符与标记字符），值非 str 即拒绝；
- ID 词法受限：``corpus_id``/``doc_id`` 字符集固定，杜绝路径拼接与
  collection 名注入；
- 全部字符串字段拒绝控制字符（含 NUL）；正文非空白且限长；
- 文件大小、行数超限即预检失败；
- 非法 UTF-8 / 非法 JSON / 重复 ``doc_id`` / 非法 scope 一律预检失败，
  错误**聚合**返回（一次报全，不逐个试错）。

确定性切块（不依赖 tokenizer/网络/环境随机性）：

- 纯字符滑窗：``CHUNK_SIZE_CHARS`` 窗口、``CHUNK_OVERLAP_CHARS`` 重叠，
  步长 = size - overlap；末尾不足一个完整步长的尾巴自然成短块；
- ``chunk_id = f"{doc_id}::c{index:04d}"``：同一输入任何时刻重放得到逐位
  一致的 chunk 序列与 identity（``doc_id`` 词法已禁止 ``::``，无歧义）。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = [
    "CHUNK_OVERLAP_CHARS",
    "CHUNK_SIZE_CHARS",
    "MAX_CONTENT_CHARS",
    "MAX_DOCUMENTS",
    "MAX_MANIFEST_BYTES",
    "ManifestDocument",
    "ManifestValidationError",
    "ManifestPreview",
    "chunk_content",
    "chunk_id_for",
    "corpus_collection_name",
    "preview_manifest",
]

# ---- 词法与限额（固定、可测试；不按环境变化） --------------------------

#: corpus_id 词法（同时是 collection 名成分；拒绝路径/下划线开头/大写）。
_CORPUS_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{2,47}$")
#: doc_id 词法（禁止 ``::`` 以保证 chunk_id 无歧义；拒绝路径分隔符）。
_DOC_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
#: heritage_id 词法（拒绝路径分隔符与标记字符）。
_HERITAGE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
#: language 词法（BCP-47 简化子集）。
_LANGUAGE_PATTERN = re.compile(r"^[a-z]{2,8}(-[A-Za-z0-9]{1,8})*$")
#: 控制字符（拒绝于全部字符串字段；含 NUL）。
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

#: metadata 白名单键（封闭集合；未知键即预检失败）。
_ALLOWED_METADATA_KEYS = frozenset({"heritage_id", "catalog_digest"})

MAX_MANIFEST_BYTES = 10 * 1024 * 1024  # 清单文件字节上限
MAX_DOCUMENTS = 10_000  # 清单文档数上限
MAX_CONTENT_CHARS = 50_000  # 单文档正文上限
MAX_TITLE_CHARS = 255
MAX_SOURCE_CHARS = 255
MAX_LICENSE_CHARS = 128

#: 确定性切块参数（字符级；与嵌入模型无关）。
CHUNK_SIZE_CHARS = 500
CHUNK_OVERLAP_CHARS = 50


class ManifestValidationError(ValueError):
    """预检失败（错误聚合；不产生任何副作用）。"""

    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = tuple(errors)
        super().__init__(
            "导入清单预检失败（"
            + f"{len(self.errors)} 项: " + "; ".join(self.errors[:10])
            + ("; …" if len(self.errors) > 10 else "")
            + "）"
        )


class ManifestDocument(BaseModel):
    """清单行文档（严格封闭 schema；``extra="forbid"``）。"""

    model_config = ConfigDict(extra="forbid")

    doc_id: str = Field(description="文档稳定 ID（词法受限）")
    title: str = Field(description="来源标题（evidence provenance 承载）")
    content: str = Field(description="文档正文（切块与索引的唯一正文来源）")
    scope: str = Field(description="可见范围（如 public；须在 allowed_scopes 内）")
    language: str = Field(description="语言标签（BCP-47 简化子集）")
    source: str = Field(description="来源说明（可审计 provenance）")
    license: str = Field(description="许可/权利说明（可审计）")
    metadata: dict[str, str] = Field(
        default_factory=dict,
        description="安全标量 metadata（白名单键：heritage_id、catalog_digest）",
    )

    @field_validator("doc_id")
    @classmethod
    def _check_doc_id(cls, value: str) -> str:
        if not _DOC_ID_PATTERN.fullmatch(value):
            raise ValueError(f"doc_id 词法非法: {value[:32]!r}")
        return value

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str) -> str:
        _check_printable("title", value, MAX_TITLE_CHARS)
        return value

    @field_validator("content")
    @classmethod
    def _check_content(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("content 不得为空或纯空白")
        if len(value) > MAX_CONTENT_CHARS:
            raise ValueError(
                f"content 超限: {len(value)} > {MAX_CONTENT_CHARS}"
            )
        _check_control_chars("content", value)
        return value

    @field_validator("scope")
    @classmethod
    def _check_scope(cls, value: str) -> str:
        if not _LANGUAGE_LIKE_PATTERN.fullmatch(value):
            raise ValueError(f"scope 词法非法: {value[:32]!r}")
        return value

    @field_validator("language")
    @classmethod
    def _check_language(cls, value: str) -> str:
        if not _LANGUAGE_PATTERN.fullmatch(value):
            raise ValueError(f"language 词法非法: {value[:32]!r}")
        return value

    @field_validator("source", "license")
    @classmethod
    def _check_attribution(cls, value: str, info) -> str:
        limit = MAX_SOURCE_CHARS if info.field_name == "source" else MAX_LICENSE_CHARS
        _check_printable(info.field_name, value, limit)
        return value

    @field_validator("metadata")
    @classmethod
    def _check_metadata(cls, value: dict[str, str]) -> dict[str, str]:
        if "catalog_digest" in value and not re.fullmatch(r"[0-9a-f]{64}", value["catalog_digest"]):
            raise ValueError("metadata.catalog_digest 词法非法")
        unknown = set(value) - _ALLOWED_METADATA_KEYS
        if unknown:
            raise ValueError(
                f"metadata 含未登记键（白名单: {sorted(_ALLOWED_METADATA_KEYS)}）: "
                f"{sorted(unknown)}"
            )
        heritage_id = value.get("heritage_id")
        if heritage_id is not None and not _HERITAGE_ID_PATTERN.fullmatch(heritage_id):
            raise ValueError("metadata.heritage_id 词法非法")
        return value


# scope 复用 language 的受限词法（短小写标签；避免引入第二套词法）。
_LANGUAGE_LIKE_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


def _check_control_chars(field: str, value: str) -> None:
    match = _CONTROL_CHARS.search(value)
    if match:
        raise ValueError(f"{field} 含控制字符（U+{ord(match.group(0)):04X}）")


def _check_printable(field: str, value: str, max_chars: int) -> None:
    if not value.strip():
        raise ValueError(f"{field} 不得为空或纯空白")
    if len(value) > max_chars:
        raise ValueError(f"{field} 超限: {len(value)} > {max_chars}")
    _check_control_chars(field, value)


def chunk_id_for(doc_id: str, chunk_index: int) -> str:
    """确定性 chunk identity（``doc_id`` 词法已禁止 ``::``）。"""
    return f"{doc_id}::c{chunk_index:04d}"


def chunk_content(content: str) -> list[str]:
    """确定性字符滑窗切块（同输入逐位一致；不依赖 tokenizer/网络）。"""
    if not content:
        raise ValueError("content 不得为空")
    size = CHUNK_SIZE_CHARS
    overlap = CHUNK_OVERLAP_CHARS
    if overlap >= size:
        raise ValueError("CHUNK_OVERLAP_CHARS 必须小于 CHUNK_SIZE_CHARS")
    step = size - overlap
    if len(content) <= size:
        return [content]
    return [content[i:i + size] for i in range(0, len(content) - overlap, step)]


def corpus_collection_name(revision_id: str) -> str:
    """per-revision Chroma collection 名（``kb-<revision_id>``）。

    ``revision_id`` 词法 ≤48 字符 → collection 名 ≤51，满足 Chroma
    [3, 63] 限制；collection 与 revision 一一对应（identity 可追溯，
    MySQL ``kb_revisions.collection_name`` 全库唯一约束兜底）。
    """
    if not _CORPUS_ID_PATTERN.fullmatch(revision_id):
        raise ValueError(f"revision_id 词法非法: {revision_id[:32]!r}")
    return f"kb-{revision_id}"


@dataclass(frozen=True)
class ManifestPreview:
    """预检结果（不可变快照；同输入重放逐位一致）。

    ``manifest_hash`` 为原始清单字节 SHA-256（幂等判定的唯一依据）；
    ``chunk_count`` 按确定性切块规则计算。预检不产生任何副作用。
    """

    corpus_id: str
    manifest_hash: str
    documents: tuple[ManifestDocument, ...]
    document_count: int
    chunk_count: int
    chunk_ids_by_doc: Mapping[str, tuple[str, ...]]

    def __post_init__(self) -> None:
        object.__setattr__(self, "documents", tuple(self.documents))
        object.__setattr__(
            self,
            "chunk_ids_by_doc",
            {k: tuple(v) for k, v in self.chunk_ids_by_doc.items()},
        )


def preview_manifest(
    raw: bytes,
    *,
    corpus_id: str,
    allowed_scopes: frozenset[str] | None = None,
) -> ManifestPreview:
    """对原始清单字节做完整预检（纯函数；失败抛 ``ManifestValidationError``）。

    校验项：字节限额、严格 UTF-8、非空、逐行合法 JSON、行 schema（严格
    封闭）、``doc_id`` 重复、``scope`` 在白名单内、``corpus_id`` 词法；
    全部错误聚合返回（一次报全）。
    """
    errors: list[str] = []
    if not _CORPUS_ID_PATTERN.fullmatch(corpus_id or ""):
        raise ValueError(f"corpus_id 词法非法: {str(corpus_id)[:32]!r}")
    scopes = (
        allowed_scopes if allowed_scopes is not None else DEFAULT_SCOPES
    )
    if len(raw) > MAX_MANIFEST_BYTES:
        errors.append(
            f"清单字节超限: {len(raw)} > {MAX_MANIFEST_BYTES}"
        )
    if not raw.strip():
        raise ManifestValidationError(["清单为空文件"])
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ManifestValidationError([f"清单不是合法 UTF-8: 第 {exc.start} 字节起"]) from exc

    documents: list[ManifestDocument] = []
    seen_doc_ids: set[str] = set()
    lines = text.splitlines()
    for line_no, line in enumerate(lines, start=1):
        if not line.strip():
            continue  # 空行跳过（尾部换行常态）
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append(f"第 {line_no} 行不是合法 JSON: {exc.msg}")
            continue
        if not isinstance(payload, dict):
            errors.append(f"第 {line_no} 行不是 JSON 对象")
            continue
        try:
            doc = ManifestDocument.model_validate(payload)
        except Exception as exc:  # pydantic 校验失败（含 extra=forbid）
            errors.append(f"第 {line_no} 行 schema 校验失败: {_first_message(exc)}")
            continue
        if doc.doc_id in seen_doc_ids:
            errors.append(f"第 {line_no} 行 doc_id 重复: {doc.doc_id}")
            continue
        if doc.scope not in scopes:
            errors.append(
                f"第 {line_no} 行 scope {doc.scope!r} 不在允许范围 "
                f"{sorted(scopes)} 内"
            )
            continue
        seen_doc_ids.add(doc.doc_id)
        documents.append(doc)
    if len(documents) > MAX_DOCUMENTS:
        errors.append(f"文档数超限: {len(documents)} > {MAX_DOCUMENTS}")
    if errors:
        raise ManifestValidationError(errors)
    if not documents:
        raise ManifestValidationError(["清单不含任何有效文档行"])

    chunk_ids_by_doc: dict[str, tuple[str, ...]] = {}
    total_chunks = 0
    for doc in documents:
        pieces = chunk_content(doc.content)
        chunk_ids_by_doc[doc.doc_id] = tuple(
            chunk_id_for(doc.doc_id, i) for i in range(len(pieces))
        )
        total_chunks += len(pieces)
    return ManifestPreview(
        corpus_id=corpus_id,
        manifest_hash=hashlib.sha256(raw).hexdigest(),
        documents=tuple(documents),
        document_count=len(documents),
        chunk_count=total_chunks,
        chunk_ids_by_doc=chunk_ids_by_doc,
    )


#: 清单默认允许 scope（与检索默认一致；导入服务可显式收紧）。
DEFAULT_SCOPES: frozenset[str] = frozenset({"public"})


def _first_message(exc: Exception) -> str:
    """取 pydantic 校验错误的首条简述（聚合报告用，不泄露内容全文）。

    pydantic v2 ``ValidationError`` 的 ``str()`` 首行是计数标题，实际
    错误消息在 ``errors()[i]["msg"]``（形如 ``"Value error, <原始消息>"``），
    须剥去包装前缀取原始消息；非 pydantic 异常回退首行文本。
    """
    get_errors = getattr(exc, "errors", None)
    if callable(get_errors):
        try:
            items = get_errors()
        except Exception:  # pragma: no cover - errors() 实现异常时回退
            items = []
        for item in items:
            msg = str(item.get("msg", "")) if isinstance(item, dict) else ""
            if msg:
                prefix = "Value error, "
                if msg.startswith(prefix):
                    msg = msg[len(prefix):]
                return msg
    if isinstance(exc, ValueError) and str(exc):
        return str(exc).splitlines()[0]
    return type(exc).__name__
