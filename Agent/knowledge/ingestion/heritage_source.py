# -*- coding: utf-8 -*-
"""heritage_db 业务库只读语料源与导入预览。

定位与 owner 边界（本模块不改变任何权威关系）：

- ``heritage_db``（Django 业务库）继续是非遗项目资料的**权威事实源**；
  本模块是只读 adapter，绝不写入、绝不执行 DDL/DML、绝不迁移数据；
- canonical 语料 revision 元数据仍只存 ``heritage_agent_v1`` 的 ``kb_*``
  表（不复制业务库正文）；chunk 正文与 embedding 仍唯一存于独立索引；
- 本模块输出的候选 document 是**预览与审核原料**，不是已发布语料：
  正式导入/发布必须经用户确认许可与审核后，由操作方显式调用
  ``Agent.knowledge.ingestion.ingestion``（本模块不调用它，组合根不自动装配本模块）。

只读安全边界（fail-closed）：

- 显式 allow-list：SELECT 逐列枚举（禁止 ``SELECT *``），表名/列名全部
  来自本模块常量（非用户输入）；information_schema 查询值参数化；
- 连接必须处于 session 只读事务模式（``@@SESSION.TRANSACTION_READ_ONLY``
  = 1），否则拒绝抽取——连接工厂显式注入（无全局 ORM/连接单例），生产
  可用 ``open_read_only_heritage_connection`` 构造；绝不复用
  ``heritage_agent_v1`` 的持久化连接池作业务库事实源；
- 抽取前核对 ``information_schema`` 列集合：缺少已登记列、或出现未登记
  的发布状态列（公开状态依据失效）即拒绝抽取；
- 数据库异常包装为固定文案 ``HeritageSourceError``，不暴露错误原文/SQL/
  连接信息（仅保留异常类名作审计线索）；
- 敏感数据零接触：仅读取 ``heritage_api_heritage`` 公开资料字段；用户
  账户/Session/收藏/日志等表不在 allow-list，任何路径不可触达。

映射与清洗策略（确定性；同快照重放逐位一致）：

- 富文本：先反转义 HTML 实体、再剥离 HTML 标签、归一换行、剔除控制
  字符（含 ``\\x7f``）；发生清洗的字段计数进入预览报告（不静默）；
- 非法编码：任一已清洗字段含 Unicode 代理对即整条拒绝
  （``invalid_encoding``），不做静默替换（该行不参与聚合统计）；
- 空正文：``description`` 清洗后为空白 → 拒绝（``empty_content``）；
- 缺失名称：``name`` 清洗后为空白 → 拒绝（``missing_name``）；
- 超长正文：合成正文超过 ``MAX_CONTENT_CHARS`` → 拒绝
  （``content_too_long``），不截断；
- 图片 URL（主图/图集）**不进入语料正文**，仅计数进入预览报告；
  经纬度/拼音等非文本资料列不在 allow-list，不读取；
- 公开状态依据：``heritage_api_heritage`` 无发布/审核状态列，行存在即
  站点公开数据面；若未来出现保留发布状态列名
  （``RESERVED_PUBLISH_STATUS_COLUMNS``），列核对直接拒绝抽取，须先
  更新映射登记。注意该表 ``status`` 列是"存续状况"正文（非发布状态），
  已按内容字段映射，不在保留名单。

聚合统计口径：全部读取行中**通过清洗**的行（候选 + 除
``invalid_encoding`` 外的拒绝行）均计入空值率/分类分布/图片计数；
``invalid_encoding`` 行的字段不可信，不参与聚合。

版本与失效语义（设计；本批不执行真实导入/发布）：

- 业务资料更新 → 重新抽取的清单字节变化 → ``manifest_hash`` 变化 →
  经 ``CorpusIngestionService`` 产生**新 revision**（同 hash 幂等），
  绝不覆盖旧 revision；
- 条目删除/下架 → 新 revision 清单不再含该 ``doc_id`` → 发布指针切换
  后旧内容退出检索；旧 revision 记录与其索引保留（可审计、可回滚），
  不就地删除；
- 预览哈希口径：``manifest_hash`` 基于 canonical manifest 字节（仅含
  清单字段，不含抽取时间等易变信息），同一业务快照重复预览完全一致；
  ``license`` 为占位串（``HERITAGE_LICENSE_PLACEHOLDER``）时
  ``manifest_bytes`` 为 ``None``（fail-closed：未确认许可不得产出可
  导入清单），须以真实许可声明经 ``with_license`` 重建，并以重建后的
  字节与其 hash 作为正式导入唯一依据。
"""

from __future__ import annotations

import html as _html
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Collection, Mapping, Protocol, runtime_checkable

from Agent.core.contracts.protocols import freeze_immutable_value
from Agent.knowledge.ingestion.ingest import (
    MAX_CONTENT_CHARS,
    MAX_LICENSE_CHARS,
    preview_manifest,
)

__all__ = [
    "HERITAGE_MAPPING_VERSION",
    "HERITAGE_LICENSE_PLACEHOLDER",
    "HERITAGE_CORPUS_SCOPE",
    "HERITAGE_CORPUS_LANGUAGE",
    "SOURCE_DATABASE",
    "SOURCE_TABLE",
    "HERITAGE_SELECT_COLUMNS",
    "RESERVED_PUBLISH_STATUS_COLUMNS",
    "HeritageSourceError",
    "REJECT_EMPTY_CONTENT",
    "REJECT_MISSING_NAME",
    "REJECT_CONTENT_TOO_LONG",
    "REJECT_INVALID_ENCODING",
    "REJECT_MISSING_IDENTITY",
    "REJECT_DUPLICATE_IDENTITY",
    "HeritageCandidateDocument",
    "HeritageRejection",
    "HeritageExtraction",
    "HeritageCorpusSource",
    "MySqlHeritageCorpusSource",
    "HeritageCorpusPreview",
    "build_heritage_extraction",
    "build_heritage_corpus_preview",
    "validate_registered_columns",
    "open_read_only_heritage_connection",
]

# ---- 登记映射（allow-list；唯一事实：本常量表） ---------------------------

#: 字段映射版本（provenance 审计依据；映射变更必须升版本号）。
HERITAGE_MAPPING_VERSION = "heritage-db-mapping-v1"

#: 业务库（只读事实源）与源表。
SOURCE_DATABASE = "heritage_db"
SOURCE_TABLE = "heritage_api_heritage"

#: 显式抽取列（顺序即 SELECT 列序；禁止 SELECT *）。
#:
#: 不读取：``pinyin_name``（拼音，非语料正文）、``latitude``/``longitude``
#: （地理坐标，非文本资料）。图片 URL 仅计数，不进正文。
HERITAGE_SELECT_COLUMNS: tuple[str, ...] = (
    "id",
    "name",
    "level",
    "category",
    "region",
    "batch",
    "description",
    "history",
    "features",
    "value",
    "status",
    "protection_measures",
    "inheritors",
    "related_works",
    "main_image_url",
    "gallery_image_urls",
)

#: 保留发布状态列名（出现任一即拒绝抽取：公开状态依据失效，须先更新映射）。
#:
#: 注意 ``heritage_api_heritage.status`` 是"存续状况"正文（内容字段），
#: **不在**本名单；本名单只收未来可能新增的发布/删除语义列。
RESERVED_PUBLISH_STATUS_COLUMNS = frozenset(
    {
        "is_active",
        "is_published",
        "publish_status",
        "published_at",
        "is_deleted",
        "deleted_at",
        "is_visible",
        "audit_status",
    }
)

#: 预览清单的固定 scope / language（与 canonical 检索默认一致）。
HERITAGE_CORPUS_SCOPE = "public"
HERITAGE_CORPUS_LANGUAGE = "zh"

#: 许可占位串（fail-closed 标记：占位口径下不产出可导入清单字节）。
HERITAGE_LICENSE_PLACEHOLDER = "UNVERIFIED（许可未确认：禁止正式导入/发布）"

# ---- 拒绝原因（封闭枚举；预览报告只给原因与主键，不给正文） --------------

REJECT_EMPTY_CONTENT = "empty_content"
REJECT_MISSING_NAME = "missing_name"
REJECT_CONTENT_TOO_LONG = "content_too_long"
REJECT_INVALID_ENCODING = "invalid_encoding"
REJECT_MISSING_IDENTITY = "missing_identity"
REJECT_DUPLICATE_IDENTITY = "duplicate_identity"

_REJECTION_REASONS = frozenset(
    {
        REJECT_EMPTY_CONTENT,
        REJECT_MISSING_NAME,
        REJECT_CONTENT_TOO_LONG,
        REJECT_INVALID_ENCODING,
        REJECT_MISSING_IDENTITY,
        REJECT_DUPLICATE_IDENTITY,
    }
)


class HeritageSourceError(Exception):
    """业务库只读源失败（固定文案；不携带 SQL/连接信息/错误原文）。"""

    def __init__(self, message: str, *, error_kind: str | None = None) -> None:
        self.error_kind = error_kind
        super().__init__(message)


class _InvalidEncodingError(ValueError):
    """内部信号：字段含 Unicode 代理对（非法编码）。"""


# ---- 候选文档模型（不可变 + JSON 安全） -----------------------------------


@dataclass(frozen=True)
class HeritageCandidateDocument:
    """候选语料文档（审核原料；尚未导入任何 canonical revision）。

    ``doc_id``/``heritage_id`` 均由业务主键派生（``heritage-<pk>``），
    稳定且满足 manifest 词法；``provenance`` 递归冻结。
    """

    heritage_id: str
    doc_id: str
    title: str
    content: str
    source: str
    source_pk: int
    scope: str = HERITAGE_CORPUS_SCOPE
    language: str = HERITAGE_CORPUS_LANGUAGE
    provenance: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "provenance", freeze_immutable_value(dict(self.provenance))
        )

    def to_manifest_payload(self, *, license_statement: str) -> dict[str, Any]:
        """canonical manifest 行 payload（与 ``ManifestDocument`` schema 对齐）。"""
        return {
            "doc_id": self.doc_id,
            "title": self.title,
            "content": self.content,
            "scope": self.scope,
            "language": self.language,
            "source": self.source,
            "license": license_statement,
            "metadata": {"heritage_id": self.heritage_id},
        }


@dataclass(frozen=True)
class HeritageRejection:
    """一条候选拒绝记录（只含主键/原因/简述，不含正文与原始值）。"""

    source_pk: int | None
    reason: str
    detail: str = ""

    def __post_init__(self) -> None:
        if self.reason not in _REJECTION_REASONS:
            raise HeritageSourceError(f"未知拒绝原因: {self.reason}")


#: 抽取级行统计（全部通过清洗的读取行的聚合口径；不含任何字段原文）。
@dataclass(frozen=True)
class HeritageRowStats:
    by_level: tuple[tuple[str, int], ...] = ()
    by_category: tuple[tuple[str, int], ...] = ()
    by_region: tuple[tuple[str, int], ...] = ()
    by_batch: tuple[tuple[str, int], ...] = ()
    empty_field_counts: tuple[tuple[str, int], ...] = ()
    sanitized_field_counts: tuple[tuple[str, int], ...] = ()
    main_image_count: int = 0
    gallery_image_total: int = 0
    rows_with_gallery: int = 0
    counted_rows: int = 0


@dataclass(frozen=True)
class HeritageExtraction:
    """一次只读抽取的不可变快照（候选 + 拒绝 + 行级聚合 + 抽取事实）。"""

    candidates: tuple[HeritageCandidateDocument, ...]
    rejections: tuple[HeritageRejection, ...]
    extracted_at: str
    row_count: int
    stats: HeritageRowStats = HeritageRowStats()
    read_columns: tuple[str, ...] = HERITAGE_SELECT_COLUMNS

    def __post_init__(self) -> None:
        object.__setattr__(self, "candidates", tuple(self.candidates))
        object.__setattr__(self, "rejections", tuple(self.rejections))
        object.__setattr__(self, "read_columns", tuple(self.read_columns))


@runtime_checkable
class HeritageCorpusSource(Protocol):
    """heritage_db 语料源协议（只读；实现不得产生任何写入副作用）。"""

    def extract(self) -> HeritageExtraction:
        """抽取候选文档快照（失败抛 ``HeritageSourceError``，零副作用）。"""
        ...  # pragma: no cover


# ---- 文本清洗（确定性；全部显式策略，无静默截断） --------------------------

_HTML_TAG_PATTERN = re.compile(r"</?[A-Za-z][^>]*>|<![^>]*>")
_HTML_ENTITY_PATTERN = re.compile(r"&#?\w+;")
_CONTROL_STRIP_PATTERN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

#: 参与清洗与空值统计的文本字段（``main_image_url``/``gallery_image_urls``
#: 仅计数，不清洗进正文）。
_TEXT_FIELDS: tuple[str, ...] = (
    "name",
    "level",
    "category",
    "region",
    "batch",
    "description",
    "history",
    "features",
    "value",
    "status",
    "protection_measures",
    "inheritors",
    "related_works",
)


def _has_surrogate(value: str) -> bool:
    return any("\ud800" <= ch <= "\udfff" for ch in value)


def _sanitize_text(value: Any) -> tuple[str, bool, bool]:
    """清洗单个文本字段 → ``(清洗后文本, 是否含富文本标记, 是否含控制字符)``。

    策略：反转义实体 → 剥离标签 → ``\\r\\n``/``\\r`` 归一为 ``\\n`` →
    剔除控制字符 → 首尾去空白。非法编码（代理对）抛 ``_InvalidEncodingError``。
    """
    if value is None:
        return "", False, False
    if not isinstance(value, str):
        value = str(value)
    if _has_surrogate(value):
        raise _InvalidEncodingError()
    had_markup = bool(
        _HTML_TAG_PATTERN.search(value) or _HTML_ENTITY_PATTERN.search(value)
    )
    had_control = bool(_CONTROL_STRIP_PATTERN.search(value))
    text = _html.unescape(value)
    text = _HTML_TAG_PATTERN.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_STRIP_PATTERN.sub("", text)
    return text.strip(), had_markup, had_control


_SECTION_TITLES: tuple[tuple[str, str], ...] = (
    ("历史渊源", "history"),
    ("基本内容与特征", "features"),
    ("重要价值", "value"),
    ("存续状况", "status"),
    ("保护措施", "protection_measures"),
    ("传承人", "inheritors"),
    ("相关制品", "related_works"),
)


def _count_gallery(value: Any) -> int:
    """图集图片数（仅计数；URL 值不进入任何输出）。"""
    if value is None:
        return 0
    if isinstance(value, list):
        return len(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return 0
        return len(parsed) if isinstance(parsed, list) else 0
    return 0


def _aggregate_count(values: Collection[str]) -> tuple[tuple[str, int], ...]:
    counts: dict[str, int] = {}
    for value in values:
        key = value if value else "(未填写)"
        counts[key] = counts.get(key, 0) + 1
    return tuple(sorted(counts.items()))


def _sanitize_row(row: Mapping[str, Any]) -> tuple[dict[str, str], frozenset[str]]:
    """清洗一行全部文本字段 → ``(清洗值表, 发生富文本清洗的字段集)``。

    任一字段含代理对即整行抛 ``_InvalidEncodingError``（不做部分清洗）。
    """
    cleaned: dict[str, str] = {}
    markup_fields: set[str] = set()
    for column in _TEXT_FIELDS:
        text, had_markup, _ = _sanitize_text(row.get(column))
        cleaned[column] = text
        if had_markup:
            markup_fields.add(column)
    return cleaned, frozenset(markup_fields)


def _compose_content(cleaned: Mapping[str, str]) -> str:
    """确定性合成正文：标题行 + 资料头行 + 简介 + 固定顺序可选小节。"""
    parts = [f"《{cleaned['name']}》"]
    header: list[str] = []
    if cleaned["level"]:
        header.append(f"级别：{cleaned['level']}")
    if cleaned["category"]:
        header.append(f"类别：{cleaned['category']}")
    if cleaned["region"]:
        header.append(f"地区：{cleaned['region']}")
    if cleaned["batch"]:
        header.append(f"批次：{cleaned['batch']}")
    if header:
        parts.append("｜".join(header))
    parts.append(cleaned["description"])
    for title, column in _SECTION_TITLES:
        if cleaned[column]:
            parts.append(f"【{title}】{cleaned[column]}")
    return "\n".join(parts)


def _row_stats_contribution(
    row: Mapping[str, Any], cleaned: Mapping[str, str], markup_fields: frozenset[str]
) -> dict[str, Any]:
    """单行的聚合贡献（不含任何字段原文）。"""
    main_image = row.get("main_image_url")
    gallery = row.get("gallery_image_urls")
    gallery_total = _count_gallery(gallery)
    main_image_present = isinstance(main_image, str) and bool(main_image.strip())
    empty_image_fields: list[str] = []
    if not main_image_present:
        empty_image_fields.append("main_image_url")
    if gallery_total == 0:
        empty_image_fields.append("gallery_image_urls")
    return {
        "level": cleaned["level"],
        "category": cleaned["category"],
        "region": cleaned["region"],
        "batch": cleaned["batch"],
        "empty_fields": [column for column in _TEXT_FIELDS if not cleaned[column]],
        "empty_image_fields": empty_image_fields,
        "markup_fields": markup_fields,
        "main_image": main_image_present,
        "gallery_total": gallery_total,
        "rows_with_gallery": 1 if gallery_total > 0 else 0,
    }


def _accumulate_stats(contributions: list[dict[str, Any]]) -> HeritageRowStats:
    levels: list[str] = []
    categories: list[str] = []
    regions: list[str] = []
    batches: list[str] = []
    empty_counts: dict[str, int] = {}
    markup_counts: dict[str, int] = {}
    main_image_count = 0
    gallery_total = 0
    rows_with_gallery = 0
    for item in contributions:
        levels.append(item["level"])
        categories.append(item["category"])
        regions.append(item["region"])
        batches.append(item["batch"])
        for column in item["empty_fields"] + item["empty_image_fields"]:
            empty_counts[column] = empty_counts.get(column, 0) + 1
        for column in item["markup_fields"]:
            markup_counts[column] = markup_counts.get(column, 0) + 1
        main_image_count += 1 if item["main_image"] else 0
        gallery_total += item["gallery_total"]
        rows_with_gallery += item["rows_with_gallery"]
    return HeritageRowStats(
        by_level=_aggregate_count(levels),
        by_category=_aggregate_count(categories),
        by_region=_aggregate_count(regions),
        by_batch=_aggregate_count(batches),
        empty_field_counts=tuple(sorted(empty_counts.items())),
        sanitized_field_counts=tuple(sorted(markup_counts.items())),
        main_image_count=main_image_count,
        gallery_image_total=gallery_total,
        rows_with_gallery=rows_with_gallery,
        counted_rows=len(contributions),
    )


# ---- 抽取行 → 候选文档（纯函数；不触库） -----------------------------------


def build_heritage_extraction(
    rows: Collection[Mapping[str, Any]],
    *,
    extracted_at: str | None = None,
) -> HeritageExtraction:
    """将业务行映射为候选文档快照（纯函数；同输入逐位一致）。

    ``rows`` 为按 ``HERITAGE_SELECT_COLUMNS`` 键控的行映射（MySQL 实现负责
    转换）；清洗、拒绝判定、去重与聚合统计全部在此确定性地完成。
    """
    candidates: list[HeritageCandidateDocument] = []
    rejections: list[HeritageRejection] = []
    contributions: list[dict[str, Any]] = []
    seen_doc_ids: set[str] = set()
    for row in rows:
        pk = row.get("id")
        pk_valid = isinstance(pk, int) and not isinstance(pk, bool)
        try:
            cleaned, markup_fields = _sanitize_row(row)
        except _InvalidEncodingError:
            rejections.append(
                HeritageRejection(
                    source_pk=pk if pk_valid else None,
                    reason=REJECT_INVALID_ENCODING,
                    detail="字段含非法 Unicode 代理对（整行拒绝，不参与聚合）",
                )
            )
            continue

        contributions.append(_row_stats_contribution(row, cleaned, markup_fields))

        if not pk_valid:
            rejections.append(
                HeritageRejection(
                    source_pk=None,
                    reason=REJECT_MISSING_IDENTITY,
                    detail="主键缺失或非整数",
                )
            )
            continue

        def fail(reason: str, detail: str) -> None:
            rejections.append(
                HeritageRejection(source_pk=pk, reason=reason, detail=detail)
            )

        if not cleaned["name"]:
            fail(REJECT_MISSING_NAME, "name 清洗后为空白")
            continue
        if not cleaned["description"]:
            fail(REJECT_EMPTY_CONTENT, "description 清洗后为空白")
            continue
        content = _compose_content(cleaned)
        if len(content) > MAX_CONTENT_CHARS:
            fail(
                REJECT_CONTENT_TOO_LONG,
                f"合成正文超限: {len(content)} > {MAX_CONTENT_CHARS}",
            )
            continue

        doc_id = f"heritage-{pk}"
        if doc_id in seen_doc_ids:
            fail(REJECT_DUPLICATE_IDENTITY, "doc_id 重复")
            continue
        seen_doc_ids.add(doc_id)

        sanitized_sorted = tuple(sorted(markup_fields))
        candidates.append(
            HeritageCandidateDocument(
                heritage_id=doc_id,
                doc_id=doc_id,
                title=cleaned["name"],
                content=content,
                source=(
                    f"{SOURCE_DATABASE}.{SOURCE_TABLE}#{pk}"
                    f"（映射 {HERITAGE_MAPPING_VERSION}）"
                ),
                source_pk=pk,
                provenance={
                    "source_database": SOURCE_DATABASE,
                    "source_table": SOURCE_TABLE,
                    "source_pk": pk,
                    "mapping_version": HERITAGE_MAPPING_VERSION,
                    "visibility_basis": (
                        "heritage_api_heritage 无发布状态列，行存在即站点公开数据面"
                    ),
                    "sanitized_fields": sanitized_sorted,
                },
            )
        )

    return HeritageExtraction(
        candidates=tuple(candidates),
        rejections=tuple(rejections),
        extracted_at=(
            extracted_at if extracted_at is not None else _utc_now_iso()
        ),
        row_count=len(rows),
        stats=_accumulate_stats(contributions),
    )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---- 预览（纯函数聚合 + fail-closed 许可门） -------------------------------


@dataclass(frozen=True)
class HeritageCorpusPreview:
    """导入预览报告（不可变；同快照重放逐位一致）。

    ``manifest_hash`` 为 canonical manifest 字节 SHA-256（仅含清单字段，
    不含抽取时间等易变信息）。``license`` 为占位串时 ``manifest_bytes``
    为 ``None``（fail-closed：未确认许可不产出可导入清单）。
    """

    corpus_id: str
    mapping_version: str
    row_count: int
    candidate_count: int
    rejected: tuple[HeritageRejection, ...]
    document_count: int
    chunk_count: int
    manifest_hash: str
    manifest_byte_size: int
    manifest_bytes: bytes | None
    license_statement: str | None
    license_is_placeholder: bool
    doc_ids: tuple[str, ...]
    heritage_ids: tuple[str, ...]
    stats: HeritageRowStats
    documents: tuple[HeritageCandidateDocument, ...]

    def __post_init__(self) -> None:
        for tuple_field in (
            "rejected", "doc_ids", "heritage_ids", "documents",
        ):
            object.__setattr__(self, tuple_field, tuple(getattr(self, tuple_field)))

    @property
    def rejected_count(self) -> int:
        return len(self.rejected)

    def with_license(self, license_statement: str) -> "HeritageCorpusPreview":
        """以确认的许可声明重建预览（产出可导入清单字节；纯函数）。

        占位许可口径的预览哈希不可用于正式导入；正式导入必须以本方法
        产出的字节与其 hash 为准。
        """
        if not isinstance(license_statement, str) or not license_statement.strip():
            raise HeritageSourceError("许可声明不得为空白")
        if len(license_statement) > MAX_LICENSE_CHARS:
            raise HeritageSourceError("许可声明超长")
        return build_heritage_corpus_preview(
            self.corpus_id,
            HeritageExtraction(
                candidates=self.documents,
                rejections=self.rejected,
                extracted_at=_utc_now_iso(),
                row_count=self.row_count,
                stats=self.stats,
            ),
            license_statement=license_statement,
        )


def _serialize_manifest_lines(
    documents: tuple[HeritageCandidateDocument, ...], *, license_statement: str
) -> bytes:
    lines = [
        json.dumps(
            doc.to_manifest_payload(license_statement=license_statement),
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        for doc in documents
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


def build_heritage_corpus_preview(
    corpus_id: str,
    extraction: HeritageExtraction,
    *,
    license_statement: str | None = None,
) -> HeritageCorpusPreview:
    """构建导入预览（纯函数；不写库、不建索引、不调 embedding）。

    ``license_statement`` 为 ``None`` 时使用占位串计算哈希但不产出清单
    字节（``manifest_bytes=None``，fail-closed）。清单经
    ``preview_manifest`` 完整预检，与 C5.4 导入管线 schema 严格对齐。
    """
    license_is_placeholder = license_statement is None
    effective_license = (
        HERITAGE_LICENSE_PLACEHOLDER if license_is_placeholder else license_statement
    )
    assert effective_license is not None  # noqa: S101 - 上分支已保证
    raw = _serialize_manifest_lines(
        extraction.candidates, license_statement=effective_license
    )
    manifest_preview = preview_manifest(
        raw, corpus_id=corpus_id, allowed_scopes=frozenset({HERITAGE_CORPUS_SCOPE})
    )
    if manifest_preview.document_count != len(extraction.candidates):
        # 不应发生（候选已过词法与去重）；发生即映射实现缺陷，fail-closed。
        raise HeritageSourceError("候选文档与清单预检结果不一致，拒绝预览")

    return HeritageCorpusPreview(
        corpus_id=corpus_id,
        mapping_version=HERITAGE_MAPPING_VERSION,
        row_count=extraction.row_count,
        candidate_count=len(extraction.candidates),
        rejected=extraction.rejections,
        document_count=manifest_preview.document_count,
        chunk_count=manifest_preview.chunk_count,
        manifest_hash=manifest_preview.manifest_hash,
        manifest_byte_size=len(raw),
        manifest_bytes=None if license_is_placeholder else raw,
        license_statement=None if license_is_placeholder else license_statement,
        license_is_placeholder=license_is_placeholder,
        doc_ids=tuple(sorted(doc.doc_id for doc in extraction.candidates)),
        heritage_ids=tuple(sorted(doc.heritage_id for doc in extraction.candidates)),
        stats=extraction.stats,
        documents=extraction.candidates,
    )


# ---- 列核对（fail-closed） ------------------------------------------------


def validate_registered_columns(actual_columns: Collection[str]) -> None:
    """核对实际列集合与登记映射（缺列/出现保留发布状态列即拒绝）。"""
    actual = set(actual_columns)
    missing = sorted(set(HERITAGE_SELECT_COLUMNS) - actual)
    if missing:
        raise HeritageSourceError(
            "业务库表结构与登记映射不一致（缺少已登记列），拒绝抽取"
        )
    reserved = sorted(RESERVED_PUBLISH_STATUS_COLUMNS & actual)
    if reserved:
        raise HeritageSourceError(
            "业务库表出现未登记的发布状态列，公开状态依据失效，"
            "拒绝抽取（须先更新映射登记）"
        )


# ---- MySQL 只读实现 --------------------------------------------------------


class MySqlHeritageCorpusSource:
    """heritage_db 只读抽取器（连接工厂显式注入；无全局状态）。

    - 连接工厂必须返回**已启用 session 只读事务模式**的连接（生产用
      ``open_read_only_heritage_connection``）；抽取前双重校验
      ``SELECT DATABASE()`` 与 ``@@SESSION.TRANSACTION_READ_ONLY``，
      不满足即拒绝（fail-closed，不信任工厂声明）；
    - 仅执行参数化 information_schema 查询与显式列清单 SELECT
      （表/列名来自模块常量，非用户输入；禁止 ``SELECT *``）；
    - 每次抽取独立开闭连接；异常包装为固定文案，不泄漏 SQL/连接信息。
    """

    def __init__(self, connection_factory) -> None:
        self._connection_factory = connection_factory

    def extract(self) -> HeritageExtraction:
        extracted_at = _utc_now_iso()
        try:
            connection = self._connection_factory()
        except Exception as exc:
            raise HeritageSourceError(
                "业务库只读连接失败（安全终止；未执行任何写入）",
                error_kind=type(exc).__name__,
            ) from None
        try:
            rows, actual_columns = self._read(connection)
        except HeritageSourceError:
            raise
        except Exception as exc:
            raise HeritageSourceError(
                "业务库只读抽取失败（安全终止；未执行任何写入）",
                error_kind=type(exc).__name__,
            ) from None
        finally:
            try:
                connection.close()
            except Exception:  # pragma: no cover - 关闭失败不影响结果
                pass
        validate_registered_columns(actual_columns)
        keyed_rows = [dict(zip(HERITAGE_SELECT_COLUMNS, row)) for row in rows]
        return build_heritage_extraction(keyed_rows, extracted_at=extracted_at)

    def _read(self, connection) -> tuple[list[tuple], set[str]]:
        cursor = connection.cursor()
        try:
            cursor.execute("SELECT DATABASE()")
            row = cursor.fetchone()
            current_db = row[0] if row else None
            if current_db != SOURCE_DATABASE:
                raise HeritageSourceError(
                    "业务库连接的默认数据库与登记不符，拒绝抽取"
                )
            cursor.execute("SELECT @@SESSION.TRANSACTION_READ_ONLY")
            row = cursor.fetchone()
            if not row or row[0] != 1:
                raise HeritageSourceError(
                    "业务库连接未启用 session 只读事务模式，拒绝抽取"
                )
            cursor.execute(
                "SELECT COLUMN_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
                (SOURCE_DATABASE, SOURCE_TABLE),
            )
            actual_columns = {r[0] for r in cursor.fetchall()}
            cursor.execute(
                f"SELECT {', '.join(HERITAGE_SELECT_COLUMNS)} "
                f"FROM {SOURCE_TABLE} ORDER BY id ASC"
            )
            rows = [tuple(r) for r in cursor.fetchall()]
        finally:
            try:
                cursor.close()
            except Exception:  # pragma: no cover
                pass
        return rows, actual_columns


def open_read_only_heritage_connection(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    database: str = SOURCE_DATABASE,
    connect_timeout: int = 10,
):
    """打开 heritage_db 只读连接（生产组合根专用；调用方负责 close）。

    连接即设置并校验 session 只读事务模式（服务器强制：该连接上任何
    写入/DDL 均报错）；凭据由调用方显式传入，本函数不做任何 env 读取。
    """
    import pymysql  # 延迟导入：knowledge 纯函数层不强制依赖驱动

    connection = pymysql.connect(
        host=host,
        port=int(port),
        user=user,
        password=password,
        database=database,
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=connect_timeout,
    )
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET SESSION TRANSACTION READ ONLY")
            cursor.execute("SELECT @@SESSION.TRANSACTION_READ_ONLY")
            row = cursor.fetchone()
            if not row or row[0] != 1:
                raise HeritageSourceError("session 只读模式设置未生效，连接已关闭")
    except HeritageSourceError:
        connection.close()
        raise
    except Exception as exc:
        connection.close()
        raise HeritageSourceError(
            "业务库只读连接初始化失败（安全终止）",
            error_kind=type(exc).__name__,
        ) from None
    return connection


RO_DB_KEYS = (
    "AGENT_CORPUS_DB_HOST",
    "AGENT_CORPUS_DB_PORT",
    "AGENT_CORPUS_DB_NAME",
    "AGENT_CORPUS_DB_USER",
    "AGENT_CORPUS_DB_PASSWORD",
)

def read_ro_db_config(env: dict[str, str]) -> dict:
    """Read credentials for explicit maintenance commands; never used by the runtime."""
    missing = [key for key in RO_DB_KEYS if not (env.get(key) or "").strip()]
    if missing:
        raise HeritageSourceError(
            "heritage_db 只读凭据不完整，缺少：" + "、".join(missing)
            + "（维护命令从 Agent/.env.maintenance 读取）"
        )
    raw_port = env["AGENT_CORPUS_DB_PORT"].strip()
    try:
        port = int(raw_port)
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError as exc:
        raise HeritageSourceError(
            "AGENT_CORPUS_DB_PORT 不是合法端口"
        ) from exc
    return {
        "host": env["AGENT_CORPUS_DB_HOST"].strip(),
        "port": port,
        "user": env["AGENT_CORPUS_DB_USER"].strip(),
        "password": env["AGENT_CORPUS_DB_PASSWORD"],
        "database": env["AGENT_CORPUS_DB_NAME"].strip(),
    }
