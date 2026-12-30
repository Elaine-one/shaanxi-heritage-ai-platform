# -*- coding: utf-8 -*-
"""以公开目录的完整名称和业务标识识别查询中的实体，保留同名候选。"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Sequence

from Agent.knowledge.retrieval.lexical import subject_fragments

__all__ = [
    "EntityEntry", "DocumentReference", "SubjectMatch", "SubjectAnalysis",
    "EntityCatalog", "normalize_name",
]

_ENTITY_KINDS = frozenset({"project", "concept"})
_PERSON_NUMBER = re.compile(r"(?<![A-Za-z0-9-])[0-9]{2}-[0-9]{4}(?![A-Za-z0-9-])")
_NUMBER_WIDTH = str.maketrans("０１２３４５６７８９－", "0123456789-")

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
_MENTION_INTENT_WORDS = ("提到", "提及", "涉及", "包含", "谈到", "说过", "出现过")


@dataclass(frozen=True)
class DocumentReference:
    """同一名称可有多条关系；项目归属和来源文档始终配对保留。"""

    name: str
    kind: str
    doc_id: str
    project_id: str | None = None
    entity_id: str | None = None
    aliases: tuple[str, ...] = ()
    designation_numbers: tuple[str, ...] = ()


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
    levels: tuple[str, ...] = ()
    related_docs: tuple[str, ...] = ()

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
    项目名）；person / organization / article 通过 references 指向已发布的文档。
    ``origin``: current=当前问题；context=拼接的上一轮问题（上下文追问），
    context 主体仅用于消解追问。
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
    references: tuple[DocumentReference, ...] = ()


@dataclass(frozen=True)
class SubjectAnalysis:
    """一次查询主体分析结果（不可变）。"""

    subjects: tuple[SubjectMatch, ...] = ()
    rewritten_query: str = ""
    mention_intent: bool = False
    generic: bool = True
    region_terms: tuple[str, ...] = ()
    hints: tuple[SubjectMatch, ...] = ()

    @property
    def has_subjects(self) -> bool:
        return bool(self.subjects)


# ── 目录 ────────────────────────────────────────────────────────────────


class EntityCatalog:
    """完整词面索引。一个词面可以同时对应多个业务 ID。"""

    def __init__(self, entries: Sequence[EntityEntry] = (),
                 references: Sequence[DocumentReference] = ()) -> None:
        self._entries = {entry.entity_id: entry for entry in entries}
        self._by_surface: dict[str, list[str]] = {}
        self._references: dict[str, list[DocumentReference]] = {}
        self._people_by_number: dict[str, list[DocumentReference]] = {}
        for entry in self._entries.values():
            for name in (entry.name, *entry.aliases):
                surface = normalize_name(name)
                owners = self._by_surface.setdefault(surface, [])
                if entry.entity_id not in owners:
                    owners.append(entry.entity_id)
        for ref in references:
            for number in ref.designation_numbers:
                self._people_by_number.setdefault(number, []).append(ref)
            for surface in dict.fromkeys(normalize_name(n) for n in (ref.name, *ref.aliases)):
                self._references.setdefault(surface, []).append(ref)
        self._surfaces = sorted(
            (s for s in self._by_surface.keys() | self._references.keys() if s),
            key=lambda s: (-len(s), s),
        )

    @property
    def entries(self) -> tuple[EntityEntry, ...]:
        return tuple(self._entries.values())

    def entry(self, entity_id: str) -> EntityEntry:
        return self._entries[entity_id]

    @staticmethod
    def split_context(query: str) -> tuple[str, str]:
        segments = [seg.strip() for seg in query.splitlines() if seg.strip()]
        return "\n".join(segments[:-1]), segments[-1] if segments else ""

    def _resolve(self, surface: str, literal: str) -> SubjectMatch:
        owners = self._by_surface.get(surface, ())
        refs = self._references.get(surface, ())
        if refs and not owners:
            return SubjectMatch(literal, refs[0].name, refs[0].kind, references=tuple(refs))
        members = dict.fromkeys(
            key for owner in owners
            for key in (self.entry(owner).members or (owner,)) if key in self._entries
        )
        if len(members) == 1:
            entry = self.entry(next(iter(members)))
            alias = normalize_name(entry.name) != surface
            return SubjectMatch(literal, entry.name, "project", entity_id=entry.entity_id,
                                from_alias=alias, alias_surface=literal if alias else "")
        return SubjectMatch(literal, literal, "concept", members=tuple(members),
                            candidates=tuple(self.entry(key).name for key in members))

    @staticmethod
    def _standalone_spans(raw, spans, hints):
        """弱别名和带有未知限定语的嵌入名称，留给原问句检索，避免强制替换。"""
        fragments = [f for f, _ in subject_fragments(raw)] if spans else []
        projects = [item for _, _, item in spans if item.kind == "project"]
        for left, right, item in spans:
            # 带行政区限定的条例简称须整体命中目录，不能丢掉未核实的前缀。
            if item.kind == "article" and item.surface.endswith("条例") and item.surface != item.name:
                prefix = raw[:left].rstrip().removesuffix("的")
                if prefix.endswith(("省", "市", "区", "县")):
                    hints.append(item)
                    continue
            if item.kind in ("project", "concept"):
                before = raw[:left]
                after = raw[right:]
                coordinated = before.endswith(("和", "跟", "与", "、", "及")) or after.startswith(
                    ("和", "跟", "与", "、", "及")
                )
                # 名称后另起分句并以代词回指时，本轮已给出指代对象。
                resumed = after.lstrip("，,。；; ").startswith(("它", "他", "她", "该项目"))
                if not coordinated and not resumed:
                    if (item.from_alias and any(p.entity_id != item.entity_id for p in projects)
                            and not any(item.surface in p.name for p in projects)):
                        continue
                    # 目录外的限定语与问句中的动作前缀分开。“听某曲”的动作不属于曲名。
                    if any(f != item.surface and f.endswith(item.surface)
                           and raw[:right].endswith(f)
                           and not before.endswith(("看", "听", "学", "查", "找", "说", "介绍"))
                           and not before.endswith(_region_terms(before))
                           for f in fragments):
                        hints.append(item)
                        continue
            yield left, right, item

    def _occurrences(self, norm, positions):
        """项目名称中间可插入一个“的”，其余部分仍须合成完整目录名。"""
        joined = norm.replace("的", "")
        offsets = [i for i, c in enumerate(norm) if c != "的"]
        for surface in self._surfaces:
            left = norm.find(surface)
            while left >= 0:
                end = left + len(surface)
                yield surface, positions[left], positions[end - 1] + 1
                left = norm.find(surface, end)
            if joined == norm or surface not in self._by_surface:
                continue
            left = joined.find(surface)
            while left >= 0:
                end = left + len(surface)
                first, last = offsets[left], offsets[end - 1]
                prefix, _, suffix = norm[first:last + 1].partition("的")
                if len(prefix) >= 2 and len(suffix) >= 2 and "的" not in suffix:
                    yield surface, positions[first], positions[last] + 1
                left = joined.find(surface, end)

    def analyze(self, text: str, origin: str = "current") -> SubjectAnalysis:
        raw = text.strip()
        # 保留原句位置；从长到短占用区间，避免短别名抢占正式名称，
        # 也不让别名替换在已改写的正文上级联生效。
        letters, positions = [], []
        for i, char in enumerate(raw):
            normalized = normalize_name(char)
            letters.append(normalized)
            positions.extend([i] * len(normalized))
        norm = "".join(letters)
        occupied: set[int] = set()
        spans = []
        # 编号保留分隔符和前导零，不能用去标点的名称索引匹配长数字的子串。
        for number in _PERSON_NUMBER.finditer(raw.translate(_NUMBER_WIDTH)):
            refs = self._people_by_number.get(number[0])
            if refs:
                match = SubjectMatch(raw[number.start():number.end()], refs[0].name, "person", origin=origin,
                                     references=tuple(refs))
                spans.append((*number.span(), match))
                occupied.update(range(*number.span()))
        for surface, left, right in self._occurrences(norm, positions):
            if not occupied.isdisjoint(range(left, right)):
                continue
            # 补回成对右括号，避免别名改写后遗留孤立符号。
            if (right < len(raw) and raw[right] in "）)"
                    and raw[left:right].count("（") + raw[left:right].count("(")
                    > raw[left:right].count("）") + raw[left:right].count(")")):
                right += 1
            match = self._resolve(surface, raw[left:right])
            spans.append((left, right, replace(match, origin=origin)))
            occupied.update(range(left, right))

        hints = []
        spans = list(self._standalone_spans(raw, spans, hints))
        subjects = {}
        rewritten = raw
        for left, right, match in sorted(spans, reverse=True):
            if match.from_alias:
                rewritten = rewritten[:left] + match.name + rewritten[right:]
        for _, _, match in sorted(spans):
            key = (match.kind, match.entity_id or match.name, match.references)
            subjects.setdefault(key, match)
        return SubjectAnalysis(
            subjects=tuple(subjects.values()), rewritten_query=rewritten,
            generic=not subjects, region_terms=_region_terms(norm), hints=tuple(hints),
            mention_intent=any(word in norm for word in _MENTION_INTENT_WORDS),
        )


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
