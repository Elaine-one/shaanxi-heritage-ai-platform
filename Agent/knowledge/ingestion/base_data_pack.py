# -*- coding: utf-8 -*-
"""基础数据私有快照包（base data pack）：冻结、校验、受控导入与四向验证。

pack 是业务库（``heritage_db.heritage_api_heritage``）与被引用媒体文件的
**内容寻址快照**，目录结构固定::

    <pack_dir>/
        manifest.json      # schema/pack_kind/counts/content_hash/媒体索引
        projects.jsonl     # 每行一个项目（heritage_id + 原始字段，不改写）
        media/heritage_images/...   # 按原相对路径存放的被引用媒体

设计边界（fail-closed）：

- **字段白名单封闭**：``PACK_FIELD_WHITELIST`` 与业务表列一一对应；多余
  或缺失键一律拒绝；``raw_snapshot`` 保留原始值，不做清洗/纠正；
- **稳定身份**：``heritage_id = f"heritage-{id}"``（保留业务主键）；
- **content_hash 只由内容决定**：projects 规范化 JSON（键排序、UTF-8）+
  媒体 (path, size, sha256) 索引；排除 created_at、机器路径、导出时间等
  易变信息——同一内容重复导出得到相同 hash（测试保证）；
- **媒体路径安全**：仅接受 ``media/`` 下的相对 POSIX 路径，拒绝绝对路径、
  反斜杠、``..`` 段、空段与控制字符（杜绝路径穿越与任意文件读写）；
- **受控导入**：目标库必须显式传入且不属于 ``PROTECTED_DATABASES``；目标
  必须为空表或与 pack 幂等一致（同 id 不同内容即冲突拒绝，绝不覆盖）；
- **四向一致性**：pack ↔ MySQL ↔ Chroma（语料 manifest hash/计数/doc 集合）
  ↔ Neo4j（Heritage 节点属性与源指纹），全部以只读对比实现，发现问题以
  聚合 findings 报告（只给 ID 与字段名，不输出真实内容）。

本模块是纯函数/服务层：数据库连接、Chroma、Neo4j、嵌入等副作用全部由
调用方（``Agent/scripts/base_data_pack.py`` CLI / 测试注入）显式提供。
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Collection, Mapping, Sequence

from Agent.knowledge.ingestion.heritage_source import (
    HERITAGE_SELECT_COLUMNS,
    SOURCE_DATABASE,
    SOURCE_TABLE,
    build_heritage_corpus_preview,
    build_heritage_extraction,
)

__all__ = [
    "PACK_SCHEMA_VERSION",
    "PACK_KIND_RAW_SNAPSHOT",
    "PACK_FIELD_WHITELIST",
    "JSON_TEXT_FIELDS",
    "GRAPH_FIELDS",
    "PROTECTED_DATABASES",
    "PROJECTS_FILE_NAME",
    "MANIFEST_FILE_NAME",
    "MEDIA_PATH_ROOT",
    "BaseDataPackError",
    "MediaEntry",
    "MediaFilePlan",
    "PackManifest",
    "PackSnapshot",
    "heritage_id_for",
    "canonical_json",
    "canonical_project_row",
    "pack_content_hash",
    "resolve_media_relative_path",
    "is_safe_media_path",
    "parse_gallery_urls",
    "collect_media_references",
    "validate_pack_dir",
    "load_pack",
    "fetch_snapshot_rows",
    "build_snapshot",
    "write_snapshot_pack",
    "MediaRestorePlan",
    "plan_media_restore",
    "apply_media_restore",
    "export_snapshot",
    "ImportPlan",
    "plan_import",
    "apply_import",
    "build_corpus_preview",
    "CorpusIndexState",
    "VerifyFinding",
    "FourWayReport",
    "compare_project_rows",
    "compare_corpus_state",
    "compare_graph_rows",
    "verify_four_way",
]

# ---- 词法与常量 ------------------------------------------------------------

#: pack manifest schema 版本（结构变更必须升版本）。
PACK_SCHEMA_VERSION = "base-data-pack-v1"

#: 当前唯一支持的 pack 类别（原始快照：保留原始值，不做清洗）。
PACK_KIND_RAW_SNAPSHOT = "raw_snapshot"

#: 快照字段白名单（顺序即 SELECT 列序；与业务表列一一对应）。
PACK_FIELD_WHITELIST: tuple[str, ...] = (
    "id",
    "name",
    "pinyin_name",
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
    "latitude",
    "longitude",
)

#: 以 JSON 文本存储的列（MySQL 原生 JSON）：对比按解析后的值语义判定，
#: 避免存储层序列化差异（空格等）造成伪冲突。
JSON_TEXT_FIELDS = frozenset({"gallery_image_urls"})

#: 图谱同步覆盖的字段（与 ``SYNCED_FIELDS`` 保持同一集合；验证用）。
GRAPH_FIELDS: tuple[str, ...] = (
    "name",
    "pinyin_name",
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
    "latitude",
    "longitude",
    "main_image_url",
    "gallery_image_urls",
)

#: 受保护数据库（fail-closed：本模块任何写入动作显式拒绝这些目标）。
PROTECTED_DATABASES = frozenset({"heritage_db", "heritage_agent_v1"})

MANIFEST_FILE_NAME = "manifest.json"
PROJECTS_FILE_NAME = "projects.jsonl"
MEDIA_PATH_ROOT = "media"

CONTENT_HASH_ALGORITHM = "sha256"

_PACK_VERSION_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_HERITAGE_ID_PATTERN = re.compile(r"^heritage-[1-9][0-9]{0,17}$")
_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_MEDIA_SEGMENT_PATTERN = re.compile(r"^[A-Za-z0-9._][A-Za-z0-9._-]*$")
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

#: 业务主键 → 数值通道列。
_INT_FIELDS = frozenset({"id"})
#: 数值（可空）通道列。
_FLOAT_FIELDS = frozenset({"latitude", "longitude"})
#: 文本（可空）通道列 = 白名单 - id - 数值列（值均为 str | None）。

#: 引用媒体的字段（URL 承载）。
MEDIA_URL_FIELDS = ("main_image_url", "gallery_image_urls")

MAX_PROJECTS = 100_000
MAX_MEDIA_FILES = 100_000
MAX_MEDIA_BYTES_PER_FILE = 64 * 1024 * 1024


class BaseDataPackError(ValueError):
    """基础数据包操作被拒绝（固定安全文案；不泄露数据内容）。"""


# ---- 稳定身份与内容规范化 --------------------------------------------------


def heritage_id_for(pk: Any) -> str:
    """业务主键 → 稳定身份 ``heritage-<pk>``（词法受限）。"""
    if isinstance(pk, bool) or not isinstance(pk, int) or pk <= 0:
        raise BaseDataPackError("业务主键必须为正整数")
    return f"heritage-{pk}"


def canonical_json(value: Any) -> str:
    """确定性 JSON 序列化（键排序、紧凑分隔符、UTF-8、无转义差异）。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _normalize_json_text(field: str, value: Any) -> str:
    if not isinstance(value, str):
        raise BaseDataPackError(f"{field} 必须为 JSON 文本字符串")
    if _CONTROL_CHARS.search(value):
        raise BaseDataPackError(f"{field} 含控制字符")
    return value


def canonical_project_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """按字段白名单做**类型通道**规范化（不改写任何原始值）。

    - ``id`` → int；``latitude``/``longitude`` → float | None；
    - 其余列 → str | None（原样保留，不清洗、不 strip）；
    - ``gallery_image_urls`` 保持 JSON 文本原样（仅校验合法性）；
    - 键集合必须精确等于白名单（多余/缺失拒绝），派生键 ``heritage_id``
      允许出现（projects.jsonl 行形态），但必须与 ``id`` 派生值一致；
    - 输出恒含派生键 ``heritage_id``（稳定身份 ``heritage-<id>``）。
    """
    allowed = set(PACK_FIELD_WHITELIST) | {"heritage_id"}
    unknown = set(row) - allowed
    if unknown:
        raise BaseDataPackError(f"行含白名单外字段: {sorted(unknown)}")
    missing = set(PACK_FIELD_WHITELIST) - set(row)
    if missing:
        raise BaseDataPackError(f"行缺失白名单字段: {sorted(missing)}")

    normalized: dict[str, Any] = {}
    for field in PACK_FIELD_WHITELIST:
        value = row[field]
        if field in _INT_FIELDS:
            if isinstance(value, bool) or not isinstance(value, int):
                raise BaseDataPackError(f"{field} 必须为整数")
            normalized[field] = value
        elif field in _FLOAT_FIELDS:
            if value is None:
                normalized[field] = None
            elif isinstance(value, bool) or not isinstance(value, (int, float)):
                raise BaseDataPackError(f"{field} 必须为数值或 None")
            else:
                normalized[field] = float(value)
        elif field in JSON_TEXT_FIELDS:
            if value is None:
                raise BaseDataPackError(f"{field} 不得为 NULL")
            normalized[field] = _normalize_json_text(field, value)
        else:
            if value is None:
                normalized[field] = None
            elif isinstance(value, str):
                if _CONTROL_CHARS.search(value):
                    raise BaseDataPackError(f"{field} 含控制字符")
                normalized[field] = value
            else:
                raise BaseDataPackError(f"{field} 必须为字符串或 None")
    derived = heritage_id_for(normalized["id"])
    provided = row.get("heritage_id")
    if provided is not None and str(provided) != derived:
        raise BaseDataPackError("heritage_id 与 id 派生值不一致")
    normalized["heritage_id"] = derived
    return normalized


def _project_sort_key(row: Mapping[str, Any]) -> int:
    return int(row["id"])


def pack_content_hash(
    project_rows: Sequence[Mapping[str, Any]],
    media_entries: Sequence["MediaEntry"],
) -> str:
    """pack 内容 hash：只由 projects 规范化 JSON + 媒体 path/size/sha256 决定。

    排除 created_at、pack_version、机器路径、导出时间等一切易变信息；
    同一内容重复导出得到相同 hash（``Agent/tests/contract`` 有确定性测试）。
    """
    payload = {
        "schema": PACK_SCHEMA_VERSION,
        "projects": [
            canonical_json(canonical_project_row(row))
            for row in sorted(project_rows, key=_project_sort_key)
        ],
        "media": [
            {"relative_path": entry.relative_path, "size": entry.size, "sha256": entry.sha256}
            for entry in sorted(media_entries, key=lambda item: item.relative_path)
        ],
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


# ---- 媒体路径与 URL 解析 ----------------------------------------------------


def is_safe_media_path(relative_path: str) -> bool:
    """pack 内媒体相对路径安全词法（``media/<segments>``）。

    拒绝：绝对路径、反斜杠、``..``/``.`` 段、空段、控制字符、超长。
    """
    if not isinstance(relative_path, str) or not relative_path:
        return False
    if len(relative_path) > 512 or "\\" in relative_path or _CONTROL_CHARS.search(relative_path):
        return False
    if relative_path.startswith("/"):
        return False
    parts = relative_path.split("/")
    if len(parts) < 2 or parts[0] != MEDIA_PATH_ROOT:
        return False
    return all(
        part not in {".", ".."}
        and _MEDIA_SEGMENT_PATTERN.fullmatch(part)
        for part in parts[1:]
    )


def resolve_media_relative_path(url: Any) -> str | None:
    """媒体 URL → pack 内相对路径（``media/...``）；不可映射返回 ``None``。

    识别任何位置的 ``/media/`` 段（站点绝对路径或含域名的 URL）；映射结果
    必须通过安全词法（穿越/非法路径同样返回 ``None``，由调用方聚合报错）。
    """
    if not isinstance(url, str):
        return None
    text = url.strip()
    marker = f"/{MEDIA_PATH_ROOT}/"
    idx = text.find(marker)
    if idx < 0:
        return None
    candidate = f"{MEDIA_PATH_ROOT}/{text[idx + len(marker):]}"
    return candidate if is_safe_media_path(candidate) else None


def parse_gallery_urls(raw: Any) -> tuple[str, ...]:
    """解析 ``gallery_image_urls``（JSON 文本 → URL 元组；顺序保留）。"""
    if raw is None:
        return ()
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return ()
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise BaseDataPackError("gallery_image_urls 不是合法 JSON 文本") from exc
    else:
        parsed = raw
    if not isinstance(parsed, list):
        raise BaseDataPackError("gallery_image_urls 必须是 JSON 数组")
    urls: list[str] = []
    for item in parsed:
        if not isinstance(item, str) or not item.strip():
            raise BaseDataPackError("gallery_image_urls 含空/非字符串元素")
        urls.append(item)
    return tuple(urls)


def project_media_refs(row: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    """单个项目的媒体引用 ``((relative_path, field_name), ...)``（有序去重）。"""
    refs: list[tuple[str, str]] = []
    for field in MEDIA_URL_FIELDS:
        value = row.get(field)
        urls: tuple[str, ...]
        if field == "main_image_url":
            urls = (value,) if value else ()
        else:
            urls = parse_gallery_urls(value)
        seen: set[str] = set()
        for url in urls:
            path = resolve_media_relative_path(url)
            if path is None:
                raise BaseDataPackError(
                    f"heritage_id={row.get('heritage_id', '?')} 的 {field} "
                    "含无法映射为本地 media/ 路径的引用"
                )
            if path in seen:
                continue
            seen.add(path)
            refs.append((path, field))
    return tuple(refs)


def collect_media_references(
    project_rows: Sequence[Mapping[str, Any]],
) -> dict[str, list[dict[str, str]]]:
    """汇总全部媒体引用：``path → [{heritage_id, field}, ...]``（确定性排序）。

    同一 (path, heritage_id, field) 重复引用去重；路径按字典序、引用按
    (heritage_id, field) 排序——保证同内容任何时刻导出结构逐位一致。
    """
    grouped: dict[str, set[tuple[str, str]]] = {}
    for row in sorted(project_rows, key=_project_sort_key):
        hid = str(row["heritage_id"]) if "heritage_id" in row else heritage_id_for(row["id"])
        for path, field in project_media_refs({**row, "heritage_id": hid}):
            grouped.setdefault(path, set()).add((hid, field))
    return {
        path: [
            {"heritage_id": hid, "field": field}
            for hid, field in sorted(refs)
        ]
        for path, refs in sorted(grouped.items())
    }


# ---- manifest 模型 ----------------------------------------------------------


@dataclass(frozen=True)
class MediaEntry:
    """manifest 中的单个媒体条目（内容寻址 + 引用清单）。"""

    relative_path: str
    size: int
    sha256: str
    referenced_by: tuple[dict[str, str], ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "referenced_by", tuple(
            dict(ref) for ref in self.referenced_by
        ))

    def to_dict(self) -> dict[str, Any]:
        return {
            "relative_path": self.relative_path,
            "size": self.size,
            "sha256": self.sha256,
            "referenced_by": [dict(ref) for ref in self.referenced_by],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "MediaEntry":
        unknown = set(payload) - {"relative_path", "size", "sha256", "referenced_by"}
        if unknown:
            raise BaseDataPackError(f"manifest 媒体条目含未知键: {sorted(unknown)}")
        refs = payload.get("referenced_by")
        if not isinstance(refs, list):
            raise BaseDataPackError("manifest 媒体条目 referenced_by 必须为数组")
        normalized_refs: list[dict[str, str]] = []
        for ref in refs:
            if not isinstance(ref, dict) or set(ref) != {"heritage_id", "field"}:
                raise BaseDataPackError("manifest 媒体引用必须恰含 heritage_id/field")
            normalized_refs.append(
                {"heritage_id": str(ref["heritage_id"]), "field": str(ref["field"])}
            )
        size = payload.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise BaseDataPackError("manifest 媒体条目 size 非法")
        sha = payload.get("sha256")
        if not isinstance(sha, str) or not _HASH_PATTERN.fullmatch(sha):
            raise BaseDataPackError("manifest 媒体条目 sha256 词法非法")
        return cls(
            relative_path=str(payload.get("relative_path")),
            size=size,
            sha256=sha,
            referenced_by=tuple(normalized_refs),
        )


@dataclass(frozen=True)
class PackManifest:
    """pack manifest（``manifest.json`` 的强类型视图；封闭键集合）。"""

    schema_version: str
    pack_kind: str
    pack_version: str
    source: dict[str, str]
    created_at: str
    content_hash: str
    content_hash_algorithm: str
    counts: dict[str, int]
    projects_file: str
    field_whitelist: tuple[str, ...]
    media: tuple[MediaEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "pack_kind": self.pack_kind,
            "pack_version": self.pack_version,
            "source": dict(self.source),
            "created_at": self.created_at,
            "content_hash": self.content_hash,
            "content_hash_algorithm": self.content_hash_algorithm,
            "counts": dict(self.counts),
            "projects_file": self.projects_file,
            "field_whitelist": list(self.field_whitelist),
            "media": [entry.to_dict() for entry in self.media],
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "PackManifest":
        expected_keys = {
            "schema_version", "pack_kind", "pack_version", "source", "created_at",
            "content_hash", "content_hash_algorithm", "counts", "projects_file",
            "field_whitelist", "media",
        }
        unknown = set(payload) - expected_keys
        if unknown:
            raise BaseDataPackError(f"manifest 含未知键: {sorted(unknown)}")
        missing = expected_keys - set(payload)
        if missing:
            raise BaseDataPackError(f"manifest 缺失键: {sorted(missing)}")
        source = payload["source"]
        counts = payload["counts"]
        if not isinstance(source, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in source.items()
        ):
            raise BaseDataPackError("manifest.source 必须为字符串映射")
        if not isinstance(counts, dict) or not all(
            isinstance(v, int) and not isinstance(v, bool) and v >= 0
            for v in counts.values()
        ):
            raise BaseDataPackError("manifest.counts 必须为非负整数映射")
        media_payload = payload["media"]
        if not isinstance(media_payload, list):
            raise BaseDataPackError("manifest.media 必须为数组")
        whitelist = payload["field_whitelist"]
        if not isinstance(whitelist, list) or not all(isinstance(k, str) for k in whitelist):
            raise BaseDataPackError("manifest.field_whitelist 必须为字符串数组")
        projects_file = payload["projects_file"]
        if projects_file != PROJECTS_FILE_NAME:
            raise BaseDataPackError(
                f"manifest.projects_file 必须为 {PROJECTS_FILE_NAME!r}"
            )
        return cls(
            schema_version=str(payload["schema_version"]),
            pack_kind=str(payload["pack_kind"]),
            pack_version=str(payload["pack_version"]),
            source={str(k): str(v) for k, v in source.items()},
            created_at=str(payload["created_at"]),
            content_hash=str(payload["content_hash"]),
            content_hash_algorithm=str(payload["content_hash_algorithm"]),
            counts={str(k): int(v) for k, v in counts.items()},
            projects_file=str(projects_file),
            field_whitelist=tuple(str(k) for k in whitelist),
            media=tuple(MediaEntry.from_dict(item) for item in media_payload),
        )


@dataclass(frozen=True)
class PackSnapshot:
    """已通过校验的 pack 内存表示（manifest + 规范化项目行）。"""

    manifest: PackManifest
    projects: tuple[dict[str, Any], ...]
    pack_dir: Path

    @property
    def project_count(self) -> int:
        return len(self.projects)

    def media_paths(self) -> frozenset[str]:
        return frozenset(entry.relative_path for entry in self.manifest.media)


@dataclass(frozen=True)
class PackValidationReport:
    """pack 校验报告（错误聚合；``ok`` 为真才可加载/导入）。"""

    ok: bool
    errors: tuple[str, ...]
    project_count: int
    media_count: int


# ---- pack 校验与加载 --------------------------------------------------------


def _read_projects_bytes(pack_dir: Path) -> bytes:
    path = pack_dir / PROJECTS_FILE_NAME
    if not path.is_file():
        raise BaseDataPackError(f"缺少 {PROJECTS_FILE_NAME}")
    return path.read_bytes()


def _parse_projects(raw: bytes) -> list[dict[str, Any]]:
    """解析 projects.jsonl：逐行 JSON 对象 + 类型通道规范化（聚合报错）。"""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BaseDataPackError(f"{PROJECTS_FILE_NAME} 不是合法 UTF-8") from exc
    errors: list[str] = []
    rows: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            errors.append(f"第 {line_no} 行不是合法 JSON: {exc.msg}")
            continue
        if not isinstance(payload, dict):
            errors.append(f"第 {line_no} 行不是 JSON 对象")
            continue
        try:
            rows.append(canonical_project_row(payload))
        except BaseDataPackError as exc:
            errors.append(f"第 {line_no} 行字段校验失败: {exc}")
    if errors:
        raise BaseDataPackError(
            f"{PROJECTS_FILE_NAME} 校验失败（{len(errors)} 项）: " + "; ".join(errors[:10])
        )
    return rows


def _validate_projects(
    rows: Sequence[Mapping[str, Any]], errors: list[str]
) -> tuple[bool, bool]:
    """结构不变式：ID 唯一、heritage_id 与 id 一致、按 id 升序。

    返回 ``(ids_unique, ordered)``，供 content_hash 校验判断前置结构错误。
    """
    seen: dict[str, int] = {}
    previous_id: int | None = None
    ids_unique = True
    ordered = True
    for row in rows:
        pk = int(row["id"])
        hid = str(row["heritage_id"])
        if heritage_id_for(pk) != hid:
            errors.append(f"heritage_id 与 id 不一致: {hid}")
        if hid in seen:
            ids_unique = False
            errors.append(f"稳定 ID 重复: {hid}")
        seen[hid] = pk
        if previous_id is not None and pk <= previous_id:
            ordered = False
            errors.append(f"项目未按 id 升序排列: {pk}")
        previous_id = pk
    return ids_unique, ordered


def _file_sha256(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            block = handle.read(1024 * 1024)
            if not block:
                break
            size += len(block)
            digest.update(block)
    return size, digest.hexdigest()


def validate_pack_dir(pack_dir: Path) -> PackValidationReport:
    """对 pack 目录做完整校验（只读；错误聚合；不修改任何文件）。

    校验项：manifest schema 封闭、schema/kind/白名单版本一致、projects 行
    不变式、媒体路径安全、媒体文件存在且 size/sha256 匹配、引用闭合
    （项目引用 ⊆ manifest.media 且 referenced_by 与解析结果一致）、
    content_hash 重算一致。
    """
    errors: list[str] = []
    pack_dir = Path(pack_dir)
    manifest_path = pack_dir / MANIFEST_FILE_NAME
    if not manifest_path.is_file():
        raise BaseDataPackError(f"缺少 {MANIFEST_FILE_NAME}")
    try:
        payload = json.loads(manifest_path.read_bytes().decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise BaseDataPackError(f"{MANIFEST_FILE_NAME} 不是合法 UTF-8 JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise BaseDataPackError(f"{MANIFEST_FILE_NAME} 顶层必须是 JSON 对象")
    try:
        manifest = PackManifest.from_dict(payload)
    except BaseDataPackError as exc:
        raise BaseDataPackError(f"manifest 结构非法: {exc}") from exc

    if manifest.schema_version != PACK_SCHEMA_VERSION:
        errors.append(
            f"schema_version 不支持: {manifest.schema_version!r}（应为 {PACK_SCHEMA_VERSION!r}）"
        )
    if manifest.pack_kind != PACK_KIND_RAW_SNAPSHOT:
        errors.append(f"pack_kind 不支持: {manifest.pack_kind!r}")
    if not _PACK_VERSION_PATTERN.fullmatch(manifest.pack_version or ""):
        errors.append(f"pack_version 词法非法: {manifest.pack_version[:32]!r}")
    if not manifest.created_at.strip():
        errors.append("created_at 不得为空")
    if not _HASH_PATTERN.fullmatch(manifest.content_hash or ""):
        errors.append("content_hash 词法非法（应为 64 位小写十六进制）")
    if manifest.content_hash_algorithm != CONTENT_HASH_ALGORITHM:
        errors.append(
            f"content_hash_algorithm 不支持: {manifest.content_hash_algorithm!r}"
        )
    if manifest.field_whitelist != PACK_FIELD_WHITELIST:
        errors.append("field_whitelist 与本实现白名单不一致（拒绝跨版本 pack）")

    rows_parsed_ok = True
    try:
        rows = _parse_projects(_read_projects_bytes(pack_dir))
    except BaseDataPackError as exc:
        errors.append(str(exc))
        rows = []
        rows_parsed_ok = False
    ids_unique, project_order_ok = _validate_projects(rows, errors)
    if len(rows) > MAX_PROJECTS:
        errors.append(f"项目数超限: {len(rows)} > {MAX_PROJECTS}")
    if len(manifest.media) > MAX_MEDIA_FILES:
        errors.append(f"媒体条目数超限: {len(manifest.media)} > {MAX_MEDIA_FILES}")

    hid_set = {str(row["heritage_id"]) for row in rows}

    # 媒体条目：路径安全、无重复、文件存在、size/sha256 匹配。
    seen_media_paths: set[str] = set()
    media_root = pack_dir
    media_ok: list[MediaEntry] = []
    for entry in manifest.media:
        path = entry.relative_path
        if not is_safe_media_path(path):
            errors.append(f"媒体路径不安全: {path[:80]!r}")
            continue
        if path in seen_media_paths:
            errors.append(f"媒体路径重复: {path[:80]!r}")
            continue
        seen_media_paths.add(path)
        for ref in entry.referenced_by:
            if ref["heritage_id"] not in hid_set:
                errors.append(
                    f"媒体 {path[:80]!r} 引用了不存在的项目: {ref['heritage_id']}"
                )
        file_path = media_root / Path(*path.split("/"))
        if not file_path.is_file():
            errors.append(f"媒体文件缺失: {path[:80]!r}")
            continue
        size, sha = _file_sha256(file_path)
        if size != entry.size:
            errors.append(f"媒体 size 不匹配: {path[:80]!r}（manifest {entry.size} / 实际 {size}）")
        if sha != entry.sha256:
            errors.append(f"媒体 sha256 不匹配: {path[:80]!r}")
            continue
        media_ok.append(entry)

    # 引用闭合：项目解析出的引用 ⊆ manifest.media；media.referenced_by 与解析一致。
    if rows and rows_parsed_ok:
        try:
            expected_refs = collect_media_references(rows)
        except BaseDataPackError as exc:
            errors.append(f"项目媒体引用解析失败: {exc}")
            expected_refs = {}
        manifest_paths = seen_media_paths
        for row in rows:
            try:
                refs = project_media_refs(row)
            except BaseDataPackError:
                continue
            for path, _field in refs:
                if path not in manifest_paths:
                    errors.append(
                        f"项目 {row['heritage_id']} 引用的媒体不在 manifest: {path[:80]!r}"
                    )
        for path, refs in expected_refs.items():
            entry = next((m for m in manifest.media if m.relative_path == path), None)
            if entry is None:
                continue
            actual = [dict(ref) for ref in entry.referenced_by]
            if actual != refs:
                errors.append(f"媒体引用清单与项目解析不一致: {path[:80]!r}")

    # content_hash 重算（media 取 hash 校验通过的条目；存在 hash 不匹配时必然报错）。
    if rows_parsed_ok and ids_unique and project_order_ok:
        recomputed = pack_content_hash(rows, media_ok)
        if recomputed != manifest.content_hash:
            errors.append(
                f"content_hash 重算不一致: manifest {manifest.content_hash[:12]}… / 实际 {recomputed[:12]}…"
            )

    counts_ok = (
        manifest.counts.get("projects") == len(rows)
        and manifest.counts.get("media_files") == len(manifest.media)
    )
    if not counts_ok:
        errors.append("manifest.counts 与实际不符")

    return PackValidationReport(
        ok=not errors,
        errors=tuple(errors),
        project_count=len(rows),
        media_count=len(manifest.media),
    )


def load_pack(pack_dir: Path) -> PackSnapshot:
    """加载 pack（先完整校验；任何错误即拒绝，不返回半校验状态）。"""
    report = validate_pack_dir(pack_dir)
    if not report.ok:
        raise BaseDataPackError(
            f"pack 校验失败（{len(report.errors)} 项）: " + "; ".join(report.errors[:10])
        )
    rows = _parse_projects(_read_projects_bytes(Path(pack_dir)))
    manifest = PackManifest.from_dict(
        json.loads((Path(pack_dir) / MANIFEST_FILE_NAME).read_bytes().decode("utf-8"))
    )
    return PackSnapshot(
        manifest=manifest,
        projects=tuple(rows),
        pack_dir=Path(pack_dir),
    )


# ---- 导出（只读快照冻结） ---------------------------------------------------


def fetch_snapshot_rows(
    connection,
    *,
    table: str = SOURCE_TABLE,
) -> list[dict[str, Any]]:
    """从业务连接读取快照行（显式列清单 SELECT；只读；行规范化）。"""
    columns = ", ".join(PACK_FIELD_WHITELIST)
    cursor = connection.cursor()
    try:
        cursor.execute(f"SELECT {columns} FROM {table} ORDER BY id ASC")
        fetched = cursor.fetchall()
        names = [column[0] for column in cursor.description or ()]
    finally:
        try:
            cursor.close()
        except Exception:  # pragma: no cover - 游标关闭失败不影响只读路径
            pass
    if tuple(names) != PACK_FIELD_WHITELIST:
        raise BaseDataPackError("快照源列结构不匹配（拒绝导出）")
    return [canonical_project_row(dict(zip(names, row))) for row in fetched]


@dataclass(frozen=True)
class MediaFilePlan:
    """待写入 pack 的单个媒体文件计划（源绝对路径 + pack 相对路径）。"""

    source_path: Path
    relative_path: str
    size: int
    sha256: str


@dataclass(frozen=True)
class SnapshotExport:
    """一次导出的完整产物（写盘前可整体 dry-run 预览）。"""

    manifest: PackManifest
    projects_bytes: bytes
    media_files: tuple[MediaFilePlan, ...]

    @property
    def content_hash(self) -> str:
        return self.manifest.content_hash


def build_snapshot(
    rows: Sequence[Mapping[str, Any]],
    media_root: Path,
    *,
    pack_version: str,
    source: Mapping[str, str],
    created_at: str,
) -> SnapshotExport:
    """由行与媒体目录构建快照产物（只读；不写盘；同输入逐位一致）。

    - 行按 id 升序规范化；projects.jsonl 每行 ``canonical_json``；
    - 媒体只收录被 ``main_image_url`` / ``gallery_image_urls`` 引用的文件；
    - ``created_at``/``source`` 不参与 ``content_hash``。
    """
    if not _PACK_VERSION_PATTERN.fullmatch(pack_version or ""):
        raise BaseDataPackError(f"pack_version 词法非法: {pack_version[:32]!r}")
    normalized_rows = [canonical_project_row(row) for row in rows]
    if len(normalized_rows) > MAX_PROJECTS:
        raise BaseDataPackError(f"项目数超限: {len(normalized_rows)} > {MAX_PROJECTS}")
    references = collect_media_references(normalized_rows)

    media_files: list[MediaFilePlan] = []
    media_entries: list[MediaEntry] = []
    for path, refs in references.items():
        source_path = Path(media_root) / Path(*path.split("/"))
        if not source_path.is_file():
            raise BaseDataPackError(f"被引用媒体文件缺失: {path[:80]!r}")
        size, sha = _file_sha256(source_path)
        if size > MAX_MEDIA_BYTES_PER_FILE:
            raise BaseDataPackError(f"媒体文件超限: {path[:80]!r}")
        media_files.append(
            MediaFilePlan(
                source_path=source_path, relative_path=path, size=size, sha256=sha
            )
        )
        media_entries.append(
            MediaEntry(
                relative_path=path, size=size, sha256=sha, referenced_by=tuple(refs)
            )
        )

    content_hash = pack_content_hash(normalized_rows, media_entries)
    projects_bytes = (
        "\n".join(canonical_json(row) for row in normalized_rows) + "\n"
    ).encode("utf-8")
    manifest = PackManifest(
        schema_version=PACK_SCHEMA_VERSION,
        pack_kind=PACK_KIND_RAW_SNAPSHOT,
        pack_version=pack_version,
        source={str(k): str(v) for k, v in source.items()},
        created_at=created_at,
        content_hash=content_hash,
        content_hash_algorithm=CONTENT_HASH_ALGORITHM,
        counts={
            "projects": len(normalized_rows),
            "media_files": len(media_entries),
            "media_refs": sum(len(entry.referenced_by) for entry in media_entries),
        },
        projects_file=PROJECTS_FILE_NAME,
        field_whitelist=PACK_FIELD_WHITELIST,
        media=tuple(media_entries),
    )
    return SnapshotExport(
        manifest=manifest, projects_bytes=projects_bytes, media_files=tuple(media_files)
    )


def write_snapshot_pack(export: SnapshotExport, output_dir: Path) -> None:
    """原子写快照目录；已存在的非空目录拒绝覆盖（原始快照不可变）。"""
    output = Path(output_dir)
    if output.exists() and any(output.iterdir()):
        raise BaseDataPackError(f"快照目标目录非空，拒绝覆盖: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{output.name}.tmp-", dir=output.parent))
    try:
        for plan in export.media_files:
            target = temporary / Path(*plan.relative_path.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(plan.source_path, target)
        (temporary / PROJECTS_FILE_NAME).write_bytes(export.projects_bytes)
        (temporary / MANIFEST_FILE_NAME).write_bytes(
            (canonical_json_pretty(export.manifest.to_dict()) + "\n").encode("utf-8")
        )
        if output.exists():
            output.rmdir()
        temporary.rename(output)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)


@dataclass(frozen=True)
class MediaRestorePlan:
    """私有包媒体恢复到显式目标目录的预览计划（不覆盖不同内容）。"""

    pack_dir: Path
    target_media_dir: Path
    to_copy: tuple[str, ...]
    identical: tuple[str, ...]
    conflicts: tuple[str, ...]


def _media_target_suffix(relative_path: str) -> str:
    prefix = f"{MEDIA_PATH_ROOT}/"
    return relative_path[len(prefix):] if relative_path.startswith(prefix) else relative_path


def plan_media_restore(pack_dir: Path, target_media_dir: Path) -> MediaRestorePlan:
    """核对 pack 媒体与目标目录现状（只读；绝不覆盖不同内容）。

    ``target_media_dir`` 对应部署目标的 ``backend/media``；pack 内路径形如
    ``media/heritage_images/...``，恢复时去掉 ``media/`` 前缀拼到目标目录。
    已存在且 sha256/size 一致的文件视为幂等，不重写；不同内容归入冲突。
    """
    pack_root = Path(pack_dir).expanduser().resolve()
    target_root = Path(target_media_dir).expanduser().resolve()
    pack = load_pack(pack_root)
    if target_root == pack_root or pack_root in target_root.parents:
        raise BaseDataPackError("媒体恢复目标不得位于 pack 目录内部")
    to_copy: list[str] = []
    identical: list[str] = []
    conflicts: list[str] = []
    for entry in pack.manifest.media:
        relative_path = entry.relative_path
        if not is_safe_media_path(relative_path):
            raise BaseDataPackError(f"pack 媒体路径非法: {relative_path[:80]!r}")
        suffix = _media_target_suffix(relative_path)
        source = pack_root / Path(*relative_path.split("/"))
        destination = target_root / Path(*suffix.split("/"))
        if not source.is_file():
            raise BaseDataPackError(f"pack 媒体文件缺失: {relative_path[:80]!r}")
        if destination.exists():
            if not destination.is_file():
                conflicts.append(suffix)
                continue
            size, sha = _file_sha256(destination)
            if size == entry.size and sha == entry.sha256:
                identical.append(suffix)
            else:
                conflicts.append(suffix)
        else:
            to_copy.append(suffix)
    return MediaRestorePlan(
        pack_dir=pack_root,
        target_media_dir=target_root,
        to_copy=tuple(to_copy),
        identical=tuple(identical),
        conflicts=tuple(conflicts),
    )


def apply_media_restore(plan: MediaRestorePlan) -> dict[str, int]:
    """执行媒体恢复：仅新增缺失文件；冲突时整体拒绝（不覆盖、不删除）。"""
    if plan.conflicts:
        raise BaseDataPackError(
            f"媒体恢复冲突（{len(plan.conflicts)} 个文件内容不同，拒绝覆盖）"
        )
    copied = 0
    for suffix in plan.to_copy:
        source = plan.pack_dir / MEDIA_PATH_ROOT / Path(*suffix.split("/"))
        destination = plan.target_media_dir / Path(*suffix.split("/"))
        if destination.exists():
            # plan→apply 之间若出现不同内容，拒绝覆盖（TOCTOU 防护）。
            if not destination.is_file():
                raise BaseDataPackError(f"媒体恢复目标不是文件: {suffix}")
            source_size, source_sha = _file_sha256(source)
            target_size, target_sha = _file_sha256(destination)
            if (source_size, source_sha) != (target_size, target_sha):
                raise BaseDataPackError(
                    f"媒体恢复目标在预览后发生变化，拒绝覆盖: {suffix}")
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
        copied += 1
    return {"copied": copied, "identical": len(plan.identical), "conflicts": 0}


def canonical_json_pretty(value: Any) -> str:
    """manifest 落盘格式：键排序 + 两空格缩进 + UTF-8（确定性序列化）。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2)


def export_snapshot(
    connection,
    media_root: Path,
    output_dir: Path,
    *,
    pack_version: str,
    source: Mapping[str, str] | None = None,
    created_at: str,
    apply: bool,
) -> SnapshotExport:
    """只读导出快照：``apply=False`` 仅返回计划（零写盘副作用）。"""
    rows = fetch_snapshot_rows(connection)
    export = build_snapshot(
        rows,
        Path(media_root),
        pack_version=pack_version,
        source=source
        or {
            "database": SOURCE_DATABASE,
            "table": SOURCE_TABLE,
            "export_method": "Agent.scripts.base_data_pack snapshot",
        },
        created_at=created_at,
    )
    if apply:
        write_snapshot_pack(export, Path(output_dir))
    return export


# ---- 受控导入（空库或幂等；绝不覆盖既有内容） ---------------------------------


@dataclass(frozen=True)
class ImportPlan:
    """导入计划（fail-closed：``conflicts`` 非空即拒绝执行）。"""

    target_database: str
    table: str
    mode: str  # "empty"（全新插入）| "idempotent"（零动作）| "conflict"（拒绝）
    inserts: tuple[dict[str, Any], ...]
    conflicts: tuple[str, ...]

    @property
    def executable(self) -> bool:
        return self.mode in {"empty", "idempotent"} and not self.conflicts


def _values_equal(field: str, pack_value: Any, db_value: Any) -> bool:
    """字段级相等判定（JSON 文本列按解析后语义；其余精确相等）。"""
    if field in JSON_TEXT_FIELDS:
        try:
            return list(parse_gallery_urls(pack_value)) == list(parse_gallery_urls(db_value))
        except BaseDataPackError:
            return False
    return pack_value == db_value


def detect_content_conflicts(
    pack_rows: Sequence[Mapping[str, Any]],
    existing_rows: Sequence[Mapping[str, Any]],
) -> tuple[str, ...]:
    """同 id 不同内容冲突检测（只返回 ID 与字段名，不输出真实内容）。"""
    existing_by_id = {int(row["id"]): row for row in existing_rows}
    pack_by_id = {int(row["id"]): row for row in pack_rows}
    conflicts: list[str] = []
    for pk in sorted(set(existing_by_id) | set(pack_by_id)):
        pack_row = pack_by_id.get(pk)
        db_row = existing_by_id.get(pk)
        if pack_row is None:
            conflicts.append(f"id={pk}: 目标库存在 pack 未含的行")
            continue
        if db_row is None:
            continue
        differing = [
            field
            for field in PACK_FIELD_WHITELIST
            if not _values_equal(field, pack_row[field], db_row.get(field))
        ]
        if differing:
            conflicts.append(f"id={pk}: 字段内容冲突 {sorted(differing)}")
    return tuple(conflicts)


def plan_import(
    pack: PackSnapshot,
    existing_rows: Sequence[Mapping[str, Any]],
    *,
    target_database: str,
    table: str = SOURCE_TABLE,
) -> ImportPlan:
    """规划受控导入：空表全量插入；已有内容必须逐行幂等一致；冲突拒绝。"""
    target = str(target_database)
    if target in PROTECTED_DATABASES:
        raise BaseDataPackError(f"目标数据库受保护，拒绝导入: {target}")
    conflicts = detect_content_conflicts(pack.projects, existing_rows)
    if conflicts:
        return ImportPlan(
            target_database=target,
            table=table,
            mode="conflict",
            inserts=(),
            conflicts=conflicts,
        )
    existing_ids = {int(row["id"]) for row in existing_rows}
    inserts = tuple(row for row in pack.projects if int(row["id"]) not in existing_ids)
    if existing_ids and inserts:
        # 目标库只含 pack 的一部分时不能假装幂等成功：严格拒绝，要求
        # 运维使用空库或完整一致的副本；避免后续四向验证才暴露缺行。
        return ImportPlan(
            target_database=target,
            table=table,
            mode="conflict",
            inserts=(),
            conflicts=tuple(
                f"id={int(row['id'])}: 目标库缺少 pack 行" for row in inserts
            ),
        )
    return ImportPlan(
        target_database=target,
        table=table,
        mode="empty" if not existing_ids else "idempotent",
        inserts=inserts,
        conflicts=(),
    )


def apply_import(connection, plan: ImportPlan) -> dict[str, int]:
    """执行导入计划（显式列清单 INSERT；仅 empty 模式实际写行）。"""
    if plan.target_database in PROTECTED_DATABASES:
        raise BaseDataPackError(f"目标数据库受保护，拒绝写入: {plan.target_database}")
    if not plan.executable:
        raise BaseDataPackError(
            f"导入计划不可执行（mode={plan.mode}, conflicts={len(plan.conflicts)}）"
        )
    if plan.mode != "empty" or not plan.inserts:
        return {"inserted": 0}
    columns = ", ".join(PACK_FIELD_WHITELIST)
    placeholders = ", ".join(["%s"] * len(PACK_FIELD_WHITELIST))
    sql = f"INSERT INTO {plan.table} ({columns}) VALUES ({placeholders})"
    payload = [
        tuple(row[field] for field in PACK_FIELD_WHITELIST) for row in plan.inserts
    ]
    cursor = connection.cursor()
    try:
        inserted = cursor.executemany(sql, payload)
        connection.commit()
    except Exception:
        try:
            connection.rollback()
        except Exception:  # pragma: no cover - 回滚失败由调用方处置
            pass
        raise
    finally:
        try:
            cursor.close()
        except Exception:  # pragma: no cover
            pass
    return {"inserted": int(inserted or 0)}


# ---- 语料清单（复用 heritage_source 严格管线） ---------------------------------


def build_corpus_preview(pack: PackSnapshot, corpus_id: str, *,
                         license_statement: str | None = None):
    """由 pack 生成严格语料清单预览（复用 ``heritage_source`` 映射与预检）。

    ``license_statement=None`` 时走占位许可（fail-closed，不产出清单字节）；
    行投影到 ``HERITAGE_SELECT_COLUMNS``（语料映射只消费该子集）。
    """
    rows = [{col: row[col] for col in HERITAGE_SELECT_COLUMNS} for row in pack.projects]
    extraction = build_heritage_extraction(rows)
    return build_heritage_corpus_preview(corpus_id, extraction, license_statement=license_statement)


# ---- 四向一致性验证（纯对比；连接由调用方注入） -------------------------------


@dataclass(frozen=True)
class CorpusIndexState:
    """MySQL kb 元数据 + 独立索引的只读观测（verify 输入）。"""

    publication_revision_id: str | None
    revision_status: str | None
    manifest_hash: str | None
    chunk_count: int | None
    collection_name: str | None
    index_exists: bool
    index_chunk_count: int | None
    index_doc_ids: tuple[str, ...]


@dataclass(frozen=True)
class VerifyFinding:
    """四向验证发现（方向 + 代码 + 对象 ID；不携带真实内容）。"""

    direction: str
    code: str
    detail: str


@dataclass(frozen=True)
class FourWayReport:
    """四向验证报告（``ok`` 即全部方向一致）。"""

    ok: bool
    findings: tuple[VerifyFinding, ...]
    project_count: int
    media_count: int

    def summary(self) -> dict[str, Any]:
        by_direction: dict[str, list[str]] = {}
        for finding in self.findings:
            by_direction.setdefault(finding.direction, []).append(finding.code)
        return {
            "ok": self.ok,
            "project_count": self.project_count,
            "media_count": self.media_count,
            "findings_total": len(self.findings),
            "findings_by_direction": {
                key: sorted(set(values)) for key, values in sorted(by_direction.items())
            },
            "detail": [f"{f.direction}/{f.code}: {f.detail}" for f in self.findings[:50]],
        }


def compare_project_rows(
    pack_rows: Sequence[Mapping[str, Any]],
    mysql_rows: Sequence[Mapping[str, Any]],
    *,
    direction: str = "pack_mysql",
) -> tuple[VerifyFinding, ...]:
    """pack ↔ MySQL 逐行逐字段对比（JSON 文本列按解析语义）。"""
    findings: list[VerifyFinding] = []
    pack_by_id = {int(row["id"]): row for row in pack_rows}
    db_by_id = {int(row["id"]): row for row in mysql_rows}
    for pk in sorted(set(pack_by_id) - set(db_by_id)):
        findings.append(VerifyFinding(direction, "row_missing_in_mysql", f"id={pk}"))
    for pk in sorted(set(db_by_id) - set(pack_by_id)):
        findings.append(VerifyFinding(direction, "row_extra_in_mysql", f"id={pk}"))
    for pk in sorted(set(pack_by_id) & set(db_by_id)):
        pack_row, db_row = pack_by_id[pk], db_by_id[pk]
        differing = [
            field
            for field in PACK_FIELD_WHITELIST
            if not _values_equal(field, pack_row[field], db_row.get(field))
        ]
        if differing:
            findings.append(
                VerifyFinding(direction, "field_mismatch", f"id={pk} fields={sorted(differing)}")
            )
    return tuple(findings)


def compare_corpus_state(
    pack: PackSnapshot,
    state: CorpusIndexState,
    *,
    expected_manifest_hash: str,
    expected_doc_ids: Collection[str],
    expected_chunk_count: int,
    direction: str = "corpus_index",
) -> tuple[VerifyFinding, ...]:
    """MySQL kb/Chroma ↔ pack 派生语料的对比（hash/计数/doc 集合）。"""
    findings: list[VerifyFinding] = []
    if state.publication_revision_id is None:
        findings.append(VerifyFinding(direction, "no_publication", "corpus 无发布指针"))
        return tuple(findings)
    if state.revision_status != "ready":
        findings.append(
            VerifyFinding(direction, "revision_not_ready", f"status={state.revision_status}")
        )
    if state.manifest_hash != expected_manifest_hash:
        findings.append(
            VerifyFinding(
                direction,
                "manifest_hash_mismatch",
                f"kb={_short_hash(state.manifest_hash)} expected={_short_hash(expected_manifest_hash)}",
            )
        )
    if state.chunk_count != expected_chunk_count:
        findings.append(
            VerifyFinding(
                direction,
                "chunk_count_mismatch",
                f"kb={state.chunk_count} expected={expected_chunk_count}",
            )
        )
    if not state.index_exists:
        findings.append(
            VerifyFinding(direction, "index_missing", state.collection_name or "?")
        )
    else:
        if state.index_chunk_count != state.chunk_count:
            findings.append(
                VerifyFinding(
                    direction,
                    "index_count_mismatch",
                    f"index={state.index_chunk_count} revision={state.chunk_count}",
                )
            )
        expected = set(expected_doc_ids)
        actual = set(state.index_doc_ids)
        for doc_id in sorted(expected - actual):
            findings.append(VerifyFinding(direction, "index_doc_missing", doc_id))
        for doc_id in sorted(actual - expected):
            findings.append(VerifyFinding(direction, "index_doc_extra", doc_id))
    return tuple(findings)


def compare_graph_rows(
    pack_rows: Sequence[Mapping[str, Any]],
    graph_rows: Sequence[Mapping[str, Any]],
    *,
    direction: str = "graph",
) -> tuple[VerifyFinding, ...]:
    """pack ↔ Neo4j Heritage 节点对比（id 集合 + GRAPH_FIELDS 属性）。"""
    findings: list[VerifyFinding] = []
    pack_by_id = {int(row["id"]): row for row in pack_rows}
    graph_by_id = {int(row["id"]): row for row in graph_rows}
    for pk in sorted(set(pack_by_id) - set(graph_by_id)):
        findings.append(VerifyFinding(direction, "node_missing", f"id={pk}"))
    for pk in sorted(set(graph_by_id) - set(pack_by_id)):
        findings.append(VerifyFinding(direction, "node_extra", f"id={pk}"))
    for pk in sorted(set(pack_by_id) & set(graph_by_id)):
        pack_row, graph_row = pack_by_id[pk], graph_by_id[pk]
        differing = [
            field
            for field in GRAPH_FIELDS
            if not _graph_values_equal(field, pack_row.get(field), graph_row.get(field))
        ]
        if differing:
            findings.append(
                VerifyFinding(direction, "node_field_mismatch", f"id={pk} fields={sorted(differing)}")
            )
    return tuple(findings)


def _graph_values_equal(field: str, pack_value: Any, graph_value: Any) -> bool:
    """图谱属性相等判定（None ↔ None；JSON 文本列按解析语义）。"""
    if field in JSON_TEXT_FIELDS:
        try:
            return list(parse_gallery_urls(pack_value)) == list(parse_gallery_urls(graph_value))
        except BaseDataPackError:
            return False
    if pack_value is None or graph_value is None:
        return pack_value is None and graph_value is None
    if field in _FLOAT_FIELDS:
        try:
            return float(pack_value) == float(graph_value)
        except (TypeError, ValueError):
            return False
    return str(pack_value).strip() == str(graph_value).strip()


def _short_hash(value: str | None) -> str:
    return (value or "")[:12]


def verify_four_way(
    pack: PackSnapshot,
    *,
    mysql_rows: Sequence[Mapping[str, Any]],
    graph_rows: Sequence[Mapping[str, Any]] | None,
    corpus_state: CorpusIndexState | None,
    expected_manifest_hash: str,
    expected_doc_ids: Sequence[str],
    expected_chunk_count: int,
    expected_graph_fingerprint: str | None = None,
    stored_graph_fingerprint: str | None = None,
) -> FourWayReport:
    """四向一致性验证（pack ↔ MySQL ↔ Chroma ↔ Neo4j）。

    ``graph_rows=None`` / ``corpus_state=None`` 表示该方向未参与（报告注明，
    不算不一致）；图谱指纹两侧都提供时参与判定。
    """
    findings: list[VerifyFinding] = []
    findings.extend(compare_project_rows(pack.projects, mysql_rows))
    if corpus_state is not None:
        findings.extend(
            compare_corpus_state(
                pack,
                corpus_state,
                expected_manifest_hash=expected_manifest_hash,
                expected_doc_ids=expected_doc_ids,
                expected_chunk_count=expected_chunk_count,
            )
        )
    else:
        findings.append(VerifyFinding("corpus_index", "skipped", "corpus/index 未参与验证"))
    if graph_rows is not None:
        findings.extend(compare_graph_rows(pack.projects, graph_rows))
        if (
            expected_graph_fingerprint is not None
            and stored_graph_fingerprint is not None
            and expected_graph_fingerprint != stored_graph_fingerprint
        ):
            findings.append(
                VerifyFinding(
                    "graph",
                    "fingerprint_mismatch",
                    f"stored={_short_hash(stored_graph_fingerprint)} "
                    f"expected={_short_hash(expected_graph_fingerprint)}",
                )
            )
    else:
        findings.append(VerifyFinding("graph", "skipped", "Neo4j 未参与验证"))
    return FourWayReport(
        ok=not findings,
        findings=tuple(findings),
        project_count=pack.project_count,
        media_count=len(pack.manifest.media),
    )
