# -*- coding: utf-8 -*-
"""查询主体识别的实体目录：官方名/别名/地方名/上下位概念/地域/歧义。

职责（通用机制，不含针对单个查询案例的特判）：

- **目录来源二选一**：治理 JSON（env ``AGENT_KNOWLEDGE_ENTITY_CATALOG``，
  私有数据，不进仓库）或基础目录——后者在检索期从可见索引文档的
  title/heritage_id 元数据注册（``observe_documents``），保证无治理目录
  时生产可用（官方名即标题）。
- **轻量规范化**：全半角（NFKC）、大小写、空白与常见标点剔除；只做
  形态层规范化，不做任何单案例硬编码改写。
- **主体识别**：对查询片段做实体消解（整片别名/官方名匹配 > 项目官方
  名超串唯一绑定 > 概念条目歧义），未绑定且形似专名的片段保留为原始
  主体；代词开头（指代/追问）与谓词补语（「是…」）不算主体；区域泛化
  词单独归集；「提到/涉及」类正文提及意图单独标记。
- **歧义**：同一词面对应多个项目（或概念条目含多个成员项目）→
  ``candidates`` 非空，由检索层给出 ambiguous 反馈与候选证据。

本模块只做查询分析与目录管理，不做检索、不做任何 IO（JSON 加载除外）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Mapping as ABCMapping
from typing import Iterable, Mapping, Sequence

__all__ = [
    "ENTITY_CATALOG_ENV_KEY",
    "EntityEntry",
    "SubjectMatch",
    "SubjectAnalysis",
    "EntityCatalog",
    "build_entity_catalog_from_env",
    "normalize_name",
]

#: 治理目录的可选 env 键（路径指向私有 JSON；缺失/空白 = 仅基础目录）。
ENTITY_CATALOG_ENV_KEY = "AGENT_KNOWLEDGE_ENTITY_CATALOG"

_ENTITY_KINDS = frozenset({"project", "concept"})

# ── 轻量规范化 ──────────────────────────────────────────────────────────

#: 规范化时剔除的标点/装饰符号（不剔除 CJK 名称内部字）。
_NAME_STRIP_CHARS = re.compile(
    r"[\s，。！？、,.!?：:；;（）()\[\]【】「」『』·`'\"“”‘’\-—_~＆&＃#@*+]+"
)


def normalize_name(text) -> str:
    """轻量规范化：NFKC 全半角、casefold、剔除空白与装饰标点。"""
    import unicodedata

    return _NAME_STRIP_CHARS.sub("", unicodedata.normalize("NFKC", str(text or "")).casefold())


# ── 陕西省行政区划与泛化区域词（通用地域词表，非项目特判） ─────────────
_REGION_WORDS: tuple[str, ...] = (
    "西安", "咸阳", "渭南", "宝鸡", "铜川", "延安", "榆林", "汉中", "安康",
    "商洛", "陕西", "关中", "陕北", "陕南",
)
_REGION_SUFFIX = re.compile(r"(?:省|市|区|县)?$")

#: 区域词后接这些泛化词时，该片段是“区域+泛化”短语而非限定主体。
_REGION_GENERIC_TAILS = frozenset({"饮食", "美食", "小吃", "旅游", "非遗", "民俗"})

#: 「提到/涉及」类正文提及意图词。
_MENTION_INTENT_WORDS: tuple[str, ...] = (
    "提到", "提及", "涉及", "包含", "谈到", "说过", "出现过",
)

# ── 片段清理词表（通用功能词/代词/动词，非项目词） ─────────────────────
#: 片段开头的功能词/动词（最长优先）；代词剥离后片段按指代追问处理。
_LEADING_PRONOUNS: tuple[str, ...] = ("它的", "他的", "她的", "它们的", "这些", "那些", "这个", "那个", "它们")
_LEADING_PRONOUN_CHARS = frozenset("它他她其该这那")
_LEADING_WORDS: tuple[str, ...] = (
    "体验", "了解", "介绍", "比较", "对比", "代表", "属于", "类似", "推荐",
)
_LEADING_CHARS = frozenset("更最还又也才就都是有在再像算去看来听学查找试想要能会")
_TRAILING_CHARS = frozenset("的吗呢吧啊呀了都在")

#: 原始主体（未绑定目录）的形似专名判定：不得包含这些功能/量词字。
_RAW_SUBJECT_FORBIDDEN_CHARS = frozenset("个种根名条只张次样们很挺太被让使把向从对之年者")

#: 片段紧跟在谓词后时视为谓语补语而非主体（如「秦腔是蒲州梆子的别称吗」）。
_PREDICATE_CHARS = ("是", "叫", "指", "即")
_PREDICATE_WORDS: tuple[str, ...] = ("称为", "叫做", "属于", "所谓")

#: 短片段协调词（“茯茶和泡馍”中的短主体提升依据）。
_COORDINATORS = frozenset("和与及跟同")

#: 查询中的通用制作/属性词：不是项目名，也不应触发目录多候选歧义。
_GENERIC_SUBJECT_WORDS = frozenset({
    "制作", "制作工艺", "制作材料", "制作环节", "制作流程", "制作方法",
    "工艺流程", "工艺", "技艺", "材料", "环节", "流程", "步骤", "方法",
})


@dataclass(frozen=True)
class EntityEntry:
    """目录条目：项目（official name + aliases + 地域元数据）或概念（members）。"""

    entity_id: str
    name: str
    kind: str = "project"
    aliases: tuple[str, ...] = ()
    region: str | None = None
    category: str | None = None
    level: str | None = None
    members: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.entity_id or not self.name:
            raise ValueError("实体条目必须含 entity_id 与 name")
        if self.kind not in _ENTITY_KINDS:
            raise ValueError(f"实体条目 kind 非法: {self.kind}")
        if self.kind == "concept" and len(self.members) < 2:
            raise ValueError("概念条目必须包含至少两个成员项目 entity_id")


@dataclass(frozen=True)
class SubjectMatch:
    """一个被识别的查询主体。

    ``kind``: project=绑定目录项目；concept=概念/歧义组（candidates 为成员
    项目名）；raw=未绑定目录但形似专名的原始主体。
    ``origin``: current=当前问题；context=拼接的上一轮问题（上下文追问），
    context 主体不参与缺失判定。
    """

    surface: str
    name: str
    kind: str
    origin: str = "current"
    entity_id: str | None = None
    members: tuple[str, ...] = ()
    candidates: tuple[str, ...] = ()
    #: surface 是别名（而非官方名）时为 True：检索层据此改写查询。
    from_alias: bool = False
    #: 消解命中的目录词面原文（别名/嵌入面），检索层按此词面做改写；
    #: 空串表示无别名改写（官方名整片命中或原始主体）。
    alias_surface: str = ""


@dataclass(frozen=True)
class SubjectAnalysis:
    """一次查询主体分析结果（不可变）。"""

    subjects: tuple[SubjectMatch, ...] = ()
    rewritten_query: str = ""
    mention_intent: bool = False
    generic: bool = True
    region_terms: tuple[str, ...] = ()

    @property
    def has_subjects(self) -> bool:
        return bool(self.subjects)


# ── 目录 ────────────────────────────────────────────────────────────────


class EntityCatalog:
    """实体目录：治理条目 + 检索期从索引文档注册的基础条目。

    同名冲突策略：治理条目优先；基础注册不覆盖既有条目。同一 surface 对
    多个条目 → 消解时产生歧义候选。
    """

    def __init__(self, entries: Sequence[EntityEntry] = ()) -> None:
        self._entries: dict[str, EntityEntry] = {}
        #: norm surface → entity_id 列表（官方名与别名共用一张索引）。
        self._by_surface: dict[str, list[str]] = {}
        for entry in entries:
            self._register(entry)

    # -- 构建 --

    def _register(self, entry: EntityEntry, *, allow_replace: bool = False) -> None:
        key = entry.entity_id
        existing = self._entries.get(key)
        if existing is not None and not allow_replace:
            # 基础注册遇到同 id 治理条目：保留治理条目，仅补齐绑定面。
            entry = existing
        self._entries[key] = entry
        for surface in (entry.name, *entry.aliases):
            norm = normalize_name(surface)
            if not norm:
                continue
            ids = self._by_surface.setdefault(norm, [])
            if entry.entity_id not in ids:
                ids.append(entry.entity_id)

    def observe_documents(self, chunks: Iterable[object]) -> None:
        """从可见 chunk 元数据注册基础项目条目（title + heritage_id）。

        幂等：重复 chunk/同文档多 chunk 只注册一次；治理条目优先不覆盖。
        """
        for chunk in chunks:
            metadata = getattr(chunk, "metadata", None)
            if not isinstance(metadata, ABCMapping):
                continue
            title = metadata.get("title")
            if not isinstance(title, str) or not title.strip():
                continue
            entity_id = metadata.get("heritage_id")
            entity_id = entity_id if isinstance(entity_id, str) and entity_id else ""
            entry = EntityEntry(
                entity_id=entity_id or f"title:{normalize_name(title)}",
                name=title,
                kind="project",
            )
            self._register(entry)

    # -- 加载 --

    @classmethod
    def from_json(cls, path: str | Path) -> "EntityCatalog":
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(raw, Mapping):
            raise ValueError("实体目录 JSON 顶层必须是对象")
        entities_raw = raw.get("entities")
        if not isinstance(entities_raw, list):
            raise ValueError("实体目录 JSON 缺少 entities 列表")
        entries: list[EntityEntry] = []
        for index, item in enumerate(entities_raw):
            if not isinstance(item, Mapping):
                raise ValueError(f"实体目录第 {index} 条必须是对象")
            try:
                entries.append(EntityEntry(
                    entity_id=str(item.get("entity_id", "")).strip(),
                    name=str(item.get("name", "")).strip(),
                    kind=str(item.get("kind", "project")).strip(),
                    aliases=tuple(str(a).strip() for a in item.get("aliases", ()) if str(a).strip()),
                    region=(str(item["region"]).strip() if item.get("region") else None),
                    category=(str(item["category"]).strip() if item.get("category") else None),
                    level=(str(item["level"]).strip() if item.get("level") else None),
                    members=tuple(str(m).strip() for m in item.get("members", ()) if str(m).strip()),
                ))
            except ValueError as exc:
                raise ValueError(f"实体目录第 {index} 条非法: {exc}") from exc
        return cls(entries)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "EntityCatalog":
        path = str(env.get(ENTITY_CATALOG_ENV_KEY, "") or "").strip()
        if not path:
            return cls()
        return cls.from_json(path)


#: 组合根可用的显式构造入口（语义与 from_env 一致，命名面向装配层）。
def build_entity_catalog_from_env(env: Mapping[str, str]) -> EntityCatalog:
    return EntityCatalog.from_env(env)


# ── 查询分析 ────────────────────────────────────────────────────────────

def _catalog_entry(self: EntityCatalog, entity_id: str) -> EntityEntry | None:
    return self._entries.get(entity_id)


def _split_context(self, query: str) -> tuple[str, str]:
    """按换行切分拼接查询：最后一段为当前问题，其余为上下文。"""
    segments = [seg.strip() for seg in str(query or "").split("\n") if seg.strip()]
    if len(segments) <= 1:
        return "", (segments[0] if segments else "")
    return "\n".join(segments[:-1]), segments[-1]


def _strip_fragment(fragment: str) -> tuple[str, bool]:
    """剥离片段首尾功能词/代词；返回 (清理结果, 是否剥离过代词)。"""
    text = fragment.strip()
    anaphoric = False
    changed = True
    while changed and text:
        changed = False
        for word in _LEADING_PRONOUNS:
            if text.startswith(word):
                text = text[len(word):]
                anaphoric = True
                changed = True
                break
        if changed:
            continue
        for word in _LEADING_WORDS:
            if text.startswith(word):
                text = text[len(word):]
                changed = True
                break
        if changed:
            continue
        if text and text[0] in _LEADING_PRONOUN_CHARS:
            text = text[1:]
            anaphoric = True
            changed = True
            continue
        if text and text[0] in _LEADING_CHARS:
            text = text[1:]
            changed = True
            continue
        if text and text[-1] in _TRAILING_CHARS:
            text = text[:-1]
            changed = True
    return text, anaphoric


def _is_name_like(fragment: str, *, min_len: int = 3) -> bool:
    """未绑定片段的形似专名判定：纯短文本、不含功能/量词字。"""
    if not fragment:
        return False
    has_cjk = any("\u3400" <= ch <= "\u9fff" or "\U00020000" <= ch <= "\U0003134f" for ch in fragment)
    if not has_cjk:
        return False
    if len(fragment) < min_len:
        return False
    if any(ch in _RAW_SUBJECT_FORBIDDEN_CHARS for ch in fragment):
        return False
    return True


def _region_terms(norm: str) -> tuple[str, ...]:
    found: list[str] = []
    for word in _REGION_WORDS:
        index = norm.find(word)
        if index < 0:
            continue
        end = index + len(word)
        tail = norm[end:end + 1]
        if tail in ("省", "市"):
            end += 1
        found.append(norm[index:end])
    return tuple(dict.fromkeys(found))


def _is_region_generic_phrase(fragment: str, region_terms: Sequence[str]) -> bool:
    """区域词 + 泛化词结尾（如「西安饮食」）→ 区域短语而非限定主体。"""
    for term in region_terms:
        if fragment.startswith(term) and len(fragment) > len(term):
            return fragment[len(term):] in _REGION_GENERIC_TAILS
    return False


def _predicate_preceded(norm: str, surface: str) -> bool:
    """片段的 norm 文本中每次出现都紧跟谓词 → 谓语补语，不是主体。"""
    start = 0
    occurrences = 0
    predicate_hits = 0
    while True:
        index = norm.find(surface, start)
        if index < 0:
            break
        occurrences += 1
        head = norm[:index]
        if any(head.endswith(word) for word in _PREDICATE_WORDS) or (head and head[-1] in _PREDICATE_CHARS):
            predicate_hits += 1
        start = index + len(surface)
    return occurrences > 0 and predicate_hits == occurrences


def _resolve_fragment(self: EntityCatalog, fragment: str) -> SubjectMatch | None:
    """单片段实体消解：整片匹配 > 嵌入项目面 > 官方名超串唯一。"""
    norm = normalize_name(fragment)
    if not norm:
        return None

    def surface_text_for(surface_norm: str, entry: EntityEntry) -> str:
        """返回与 norm 匹配的目录词面原文（改写替换用）。"""
        for candidate in (entry.name, *entry.aliases):
            if normalize_name(candidate) == surface_norm:
                return candidate
        return surface_norm

    # 1) 片段整体等于某 surface（官方名/别名）。
    ids = self._by_surface.get(norm)
    if ids:
        entries = [e for e in (self._entries[i] for i in ids) if e.kind == "project"]
        concept_entries = [e for e in (self._entries[i] for i in ids) if e.kind == "concept"]
        if len(entries) == 1 and not concept_entries:
            entry = entries[0]
            norm_name = normalize_name(entry.name)
            matched_norm = next(
                (normalize_name(a) for a in entry.aliases if normalize_name(a) == norm),
                norm,
            )
            return SubjectMatch(
                surface=fragment, name=entry.name, kind="project",
                entity_id=entry.entity_id or None,
                from_alias=matched_norm != norm_name,
                alias_surface=surface_text_for(matched_norm, entry) if matched_norm != norm_name else "",
            )
        if concept_entries and len(entries) <= 1:
            concept = concept_entries[0]
            members = tuple(self._entries[m].name for m in concept.members if m in self._entries)
            if len(members) >= 2:
                return SubjectMatch(
                    surface=fragment, name=concept.name, kind="concept",
                    entity_id=concept.entity_id, members=concept.members,
                    candidates=members,
                )
        if len(entries) > 1:
            return SubjectMatch(
                surface=fragment, name=fragment, kind="concept",
                candidates=tuple(e.name for e in entries),
            )
        # 项目+概念同名等退化情形：按项目处理（唯一时）。
        if entries:
            entry = entries[0]
            return SubjectMatch(
                surface=fragment, name=entry.name, kind="project",
                entity_id=entry.entity_id or None,
                from_alias=normalize_name(entry.name) != norm,
            )
    # 2) 嵌入匹配：片段内出现更长的项目 surface（如「耀州窑半刀泥刻花技法」
    #    内嵌「耀州窑」）；概念面只有整片匹配才算（「青海皮影」≠「皮影」）。
    embedded: list[tuple[str, str]] = []  # (surface_norm, entity_id)
    for surface_norm, surface_ids in self._by_surface.items():
        if len(surface_norm) < 2 or surface_norm == norm:
            continue
        if surface_norm in norm:
            for entity_id in surface_ids:
                entry = self._entries[entity_id]
                if entry.kind == "project":
                    embedded.append((surface_norm, entity_id))
    if embedded:
        surface_norm, entity_id = max(embedded, key=lambda item: (len(item[0]), item[1]))
        entry = self._entries[entity_id]
        alias_surface = surface_text_for(surface_norm, entry)
        is_alias = alias_surface != entry.name
        return SubjectMatch(
            surface=fragment, name=entry.name, kind="project",
            entity_id=entry.entity_id or None,
            from_alias=is_alias,
            alias_surface=alias_surface if is_alias else "",
        )
    # 3) 官方名超串唯一绑定（如「老腔」⊂「华阴老腔」，且片段未整片命中）。
    containing: list[EntityEntry] = []
    for entry in self._entries.values():
        if entry.kind != "project":
            continue
        entry_norm = normalize_name(entry.name)
        if len(norm) < len(entry_norm) and entry_norm.find(norm) >= 0:
            containing.append(entry)
    if len(containing) == 1:
        entry = containing[0]
        return SubjectMatch(
            surface=fragment, name=entry.name, kind="project",
            entity_id=entry.entity_id or None, from_alias=True,
            alias_surface=entry.name,
        )
    if len(containing) > 1:
        return SubjectMatch(
            surface=fragment, name=fragment, kind="concept",
            candidates=tuple(e.name for e in sorted(containing, key=lambda e: e.name)),
        )
    return None


def _analyze(self: EntityCatalog, text: str, origin: str = "current") -> SubjectAnalysis:
    raw = str(text or "").strip()
    if not raw:
        return SubjectAnalysis(rewritten_query="", generic=True)
    norm = normalize_name(raw)
    regions = _region_terms(norm)
    mention_intent = any(word in norm for word in _MENTION_INTENT_WORDS)

    from . import lexical as _lexical

    subjects: list[SubjectMatch] = []
    seen_keys: set[tuple] = set()

    def add(match: SubjectMatch) -> None:
        key = (match.kind, match.entity_id, match.name, match.surface, match.origin)
        if key in seen_keys:
            return
        seen_keys.add(key)
        subjects.append(match)

    fragment_norms: list[str] = []
    for fragment, _words in _lexical.subject_fragments(raw):
        cleaned, anaphoric = _strip_fragment(fragment)
        cleaned_norm = normalize_name(cleaned)
        if not cleaned_norm:
            continue
        fragment_norms.append(cleaned_norm)
        if anaphoric:
            continue  # 指代/追问片段：不算主体（aspect/anaphora）
        if cleaned_norm in regions or _is_region_generic_phrase(cleaned_norm, regions):
            continue
        if cleaned_norm in _GENERIC_SUBJECT_WORDS:
            continue
        match = _resolve_fragment(self, cleaned)
        if match is None and regions:
            # 区域前缀兜底：合并片段（如「陕西社火」）剥掉区域前缀后再消解；
            # 仅当前缀后的剩余部分能绑定到项目/概念时才拆分
            # （「陕北说书」剩余「说书」绑不上 → 保持整体原始主体）。
            for term in sorted(regions, key=lambda value: (-len(value), value)):
                if cleaned_norm.startswith(term) and len(cleaned_norm) > len(term):
                    remainder = cleaned[len(term):]
                    bound = _resolve_fragment(self, remainder)
                    if bound is not None and bound.kind in ("project", "concept"):
                        match = bound
                        cleaned = remainder
                        cleaned_norm = normalize_name(remainder)
                    break
        if match is not None:
            # 概念/项目绑定直接采纳；带区域限定语的概念片段在消解层
            # 不会整片命中（如「青海皮影」无对应 surface），自然退回原始主体。
            add(SubjectMatch(
                surface=cleaned, name=match.name, kind=match.kind, origin=origin,
                entity_id=match.entity_id, members=match.members,
                candidates=match.candidates, from_alias=match.from_alias,
                alias_surface=match.alias_surface,
            ))
            continue
        if _is_name_like(cleaned_norm) and not _predicate_preceded(norm, cleaned_norm):
            add(SubjectMatch(surface=cleaned, name=cleaned, kind="raw", origin=origin))

    # 短片段协调提升：「茯茶和泡馍」中的 2 字主体（本身不足 3 字门槛）。
    if subjects:
        for fragment_norm in fragment_norms:
            if len(fragment_norm) != 2:
                continue
            if any(fragment_norm in s.surface for s in subjects):
                continue
            coordinated = any(
                f"{fragment_norm}{c}" in norm or f"{c}{fragment_norm}" in norm
                for c in _COORDINATORS
            )
            if (coordinated and _is_name_like(fragment_norm, min_len=2)
                    and not _predicate_preceded(norm, fragment_norm)):
                add(SubjectMatch(surface=fragment_norm, name=fragment_norm, kind="raw", origin=origin))

    rewritten = _rewrite_aliases(self, raw, subjects)
    return SubjectAnalysis(
        subjects=tuple(subjects),
        rewritten_query=rewritten,
        mention_intent=mention_intent,
        generic=not subjects,
        region_terms=regions,
    )


def _rewrite_aliases(self: EntityCatalog, raw: str, subjects: Sequence[SubjectMatch]) -> str:
    """把查询中的别名词面替换为官方名（最长优先；大小写不敏感）。

    只替换消解命中的目录词面（``alias_surface``），不吞并片段其余部分。
    """
    replacements = []
    seen: set[str] = set()
    for match in subjects:
        if match.kind != "project" or not match.from_alias:
            continue
        surface = match.alias_surface or match.surface
        if surface == match.name or surface in seen:
            continue
        seen.add(surface)
        replacements.append((surface, match.name))
    if not replacements:
        return raw
    replacements.sort(key=lambda pair: (-len(normalize_name(pair[0])), pair[0]))
    result = raw
    for surface, official in replacements:
        pattern = re.compile(re.escape(surface), re.IGNORECASE)
        result = pattern.sub(official, result)
    return result


# 以普通方法挂载（保持类 API 简洁，实现函数集中在模块层便于测试）。
EntityCatalog.split_context = _split_context  # type: ignore[attr-defined]
EntityCatalog.analyze = _analyze  # type: ignore[attr-defined]
EntityCatalog._entry = _catalog_entry  # type: ignore[attr-defined]
