# -*- coding: utf-8 -*-
"""非遗名录事实的可信度保护（平台未核验数据的确定性降级）。

业务库与知识库中的项目编号、保护单位、代表性传承人来自平台资料，尚未
逐项与官方名录独立核验，历史上存在生成式补全造成的错误值。完整数据治理
不在运行时偷偷改写库表；这里只在**证据投影边界**做保守保护：

- 提取并识别编号/保护单位/传承人字段；未带可信核验标记时统一按
  ``unverified`` 处理，同一项目出现多个不同编号时标记 ``conflict``；
- 模型可见文本中的未核验具体值替换为明确的“未核验/暂不展示”占位，
  防止模型把错误编号、传承人或保护单位复述成确定事实；
- 保留“为什么看不到”的说明与核实建议，不删除原始审计记录，不硬编码
  任何具体项目或正确编号。

原始语料、数据库与既有历史记录均不被本模块修改；新工具返回、研究记录
投影、问答证据与报告材料统一经过降级，避免未核验具体值进入模型、展示
或新落库的研究结果。官方来源核实后再展示具体值属于后续数据治理范围。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

__all__ = [
    "FACT_CREDIBILITY_NOTE",
    "FACT_CREDIBILITY_SHORT_NOTE",
    "UNVERIFIED_NUMBER_PLACEHOLDER",
    "UNVERIFIED_PROTECTION_PLACEHOLDER",
    "UNVERIFIED_INHERITORS_PLACEHOLDER",
    "normalize_roman_number",
    "extract_heritage_facts",
    "sanitize_heritage_text",
    "sanitize_heritage_payload",
    "credibility_metadata",
    "credibility_metadata_for_payload",
]

FACT_CREDIBILITY_NOTE = (
    "平台资料中的项目编号、保护单位、代表性传承人尚未与官方名录独立核验；"
    "为避免把错误或冲突值当成确定事实，具体值已隐去。"
    "需要引用时请用 internet_search/fetch_webpage 查 ihchina.cn 或政府/文旅官方来源，"
    "并注明来源与查询日期；不要凭模型记忆补全。"
)
UNVERIFIED_NUMBER_PLACEHOLDER = "〔项目编号平台资料未核验，具体值暂不展示〕"
UNVERIFIED_PROTECTION_PLACEHOLDER = "〔保护单位平台资料未核验，具体值暂不展示〕"
UNVERIFIED_INHERITORS_PLACEHOLDER = "〔代表性传承人平台资料未核验，具体名单暂不展示〕"

_ROMAN_MAP = str.maketrans({
    "Ⅰ": "I", "Ⅱ": "II", "Ⅲ": "III", "Ⅳ": "IV", "Ⅴ": "V",
    "Ⅵ": "VI", "Ⅶ": "VII", "Ⅷ": "VIII", "Ⅸ": "IX", "Ⅹ": "X",
    "Ⅺ": "XI", "Ⅻ": "XII",
})
_ROMAN_ORDERED = r"(?:XII|XI|IX|VIII|VII|VI|IV|V|III|II|I|X|Ⅻ|Ⅺ|Ⅹ|Ⅸ|Ⅷ|Ⅶ|Ⅵ|Ⅴ|Ⅳ|Ⅲ|Ⅱ|Ⅰ)"
#: 无标签的独立编号只接受多字母 ASCII 罗马数字或 Unicode 罗马数字：
#: 单字母 I/V/X 太容易与「X-1」「I-2」等非名录编号混淆；带「编号」标签时
#: 仍允许单字母。C 不是非遗名录罗马数字类别，避免误伤 C-14 测年等。
_ROMAN_STANDALONE = r"(?:XII|XI|IX|VIII|VII|VI|IV|V|III|II|Ⅻ|Ⅺ|Ⅹ|Ⅸ|Ⅷ|Ⅶ|Ⅵ|Ⅴ|Ⅳ|Ⅲ|Ⅱ|Ⅰ)"
_DASH = r"[-—–‑]"

_LABELED_NUMBER = re.compile(
    rf"(?P<prefix>(?:项目)?编号\s*[:：为是]?\s*)"
    rf"(?P<value>{_ROMAN_ORDERED}\s*{_DASH}\s*\d+)"
)
_STANDALONE_NUMBER = re.compile(
    rf"(?<![A-Za-z0-9第章节卷部篇]){_ROMAN_STANDALONE}\s*{_DASH}\s*\d+(?!\d)"
    rf"(?!\s*(?:章|节|卷|篇|条|款|项))"
)
_PROTECTION = re.compile(
    r"(?P<prefix>保护单位\s*[:：为是]?\s*)(?P<value>[^\n；;，,。]+)"
)
_INHERITORS = re.compile(
    r"(?P<prefix>(?:代表性传承人|项目传承人|传承人名单)\s*(?:包括|有|为|是)?\s*[:：]?\s*"
    r"|传承人\s*[:：]\s*)"
    r"(?P<value>[^\n；;。]+)"
)

#: 字段名本身就是名录断言时整值降级（不尝试保留名字片段）。
#: 注意图谱画像的 ``protection`` 是保护措施叙述文本（不是保护单位），
#: 不能整值替换，只在文本内按模式降级其中的编号/单位/传承人。
_WHOLE_VALUE_KEYS = frozenset({
    "official_number", "project_number", "heritage_number",
    "protection_unit", "inheritors",
})


@dataclass(frozen=True)
class HeritageFactExtraction:
    """单段文本中提取到的名录事实（仅用于可信度判定，不用于展示）。"""

    official_numbers: tuple[str, ...] = ()
    protection_units: tuple[str, ...] = ()
    inheritors: tuple[str, ...] = ()


def normalize_roman_number(value: str) -> str:
    """规范化罗马数字编号（Unicode/ASCII 与各种破折号统一为 ``VIII-1``）。"""
    text = str(value or "").strip().translate(_ROMAN_MAP)
    text = re.sub(rf"\s*{_DASH}\s*", "-", text)
    return re.sub(r"\s+", "", text).upper()


def _dedupe(values):
    seen = set()
    result = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return tuple(result)


def extract_heritage_facts(text: str) -> HeritageFactExtraction:
    """从文本中抽取编号/保护单位/传承人（只读，供冲突检测与降级）。"""
    source = str(text or "")
    numbers = [
        normalize_roman_number(match.group("value"))
        for match in _LABELED_NUMBER.finditer(source)
    ]
    numbers.extend(
        normalize_roman_number(match.group(0))
        for match in _STANDALONE_NUMBER.finditer(source)
    )
    units = [
        match.group("value").strip()
        for match in _PROTECTION.finditer(source)
        if match.group("value").strip()
    ]
    inheritors = []
    for match in _INHERITORS.finditer(source):
        value = match.group("value").strip()
        if value:
            inheritors.append(value)
    return HeritageFactExtraction(
        official_numbers=_dedupe(numbers),
        protection_units=_dedupe(units),
        inheritors=_dedupe(inheritors),
    )


def sanitize_heritage_text(text: Any, *, status: str = "unverified") -> Any:
    """把模型可见文本中的未核验名录具体值替换为明确占位。

    非字符串原样返回；不删除上下文，也不尝试猜测正确值。``status`` 仅用于
    未来可区分的核验来源，当前所有平台资料均按未核验降级。占位文本先替换
    为临时哨兵再跑规则，保证重复降级幂等（否则占位里的“保护单位/传承人”
    字样会被二次匹配）。
    """
    if not isinstance(text, str) or not text:
        return text
    if status == "verified":
        return text
    result = text
    sentinels: dict[str, str] = {}
    for index, placeholder in enumerate((
            UNVERIFIED_NUMBER_PLACEHOLDER,
            UNVERIFIED_PROTECTION_PLACEHOLDER,
            UNVERIFIED_INHERITORS_PLACEHOLDER)):
        if placeholder in result:
            token = f"\x00FACT{index}\x00"
            result = result.replace(placeholder, token)
            sentinels[token] = placeholder
    result = _LABELED_NUMBER.sub(
        lambda match: match.group("prefix") + UNVERIFIED_NUMBER_PLACEHOLDER,
        result,
    )
    result = _STANDALONE_NUMBER.sub(UNVERIFIED_NUMBER_PLACEHOLDER, result)
    result = _PROTECTION.sub(
        lambda match: match.group("prefix") + UNVERIFIED_PROTECTION_PLACEHOLDER,
        result,
    )
    result = _INHERITORS.sub(
        lambda match: match.group("prefix") + UNVERIFIED_INHERITORS_PLACEHOLDER,
        result,
    )
    for token, placeholder in sentinels.items():
        result = result.replace(token, placeholder)
    return result


def _credibility_meta_for_text(text: str) -> dict[str, Any]:
    extracted = extract_heritage_facts(text)
    number_conflict = len(extracted.official_numbers) > 1
    return {
        "status": "conflict" if number_conflict else "unverified",
        "number_conflict": number_conflict,
        "redacted_fields": [
            field for field, values in (
                ("official_number", extracted.official_numbers),
                ("protection_unit", extracted.protection_units),
                ("inheritors", extracted.inheritors),
            ) if values
        ],
    }


def _iter_strings(value: Any):
    if isinstance(value, Mapping):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_strings(item)
    elif isinstance(value, str):
        yield value


def _is_heritage_unit(value: Any) -> bool:
    return isinstance(value, Mapping) and ("heritage_id" in value or "name" in value)


def _unit_strings(unit: Mapping[str, Any]):
    """单个非遗项目自身的文本（跳过嵌套的其他项目单元，避免跨项目误判冲突）。"""
    for item_key, item_value in unit.items():
        if str(item_key) == "fact_credibility":
            continue
        if isinstance(item_value, Mapping):
            if _is_heritage_unit(item_value):
                continue
            yield from _iter_strings(item_value)
        elif isinstance(item_value, (list, tuple)):
            for item in item_value:
                if _is_heritage_unit(item):
                    continue
                yield from _iter_strings(item)
        elif isinstance(item_value, str):
            yield item_value


def _payload_units(value: Any) -> list[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        if _is_heritage_unit(value):
            units = [value]
            for child in value.values():
                if _is_heritage_unit(child) or (
                        isinstance(child, (list, tuple))
                        and any(_is_heritage_unit(item) for item in child)):
                    units.extend(_payload_units(child))
            return units
        units: list[Mapping[str, Any]] = []
        for child in value.values():
            units.extend(_payload_units(child))
        return units
    if isinstance(value, (list, tuple)):
        units = []
        for item in value:
            units.extend(_payload_units(item))
        return units
    return []


def _metadata_from_fields(fields: list[str], *, conflict: bool,
                          compact: bool) -> dict[str, Any]:
    meta = {
        "status": "conflict" if conflict else "unverified",
        "number_conflict": bool(conflict),
        "redacted_fields": list(fields),
    }
    if compact:
        return {
            **meta,
            "policy": "platform_unverified_fields_redacted",
            "note": FACT_CREDIBILITY_SHORT_NOTE,
        }
    return {
        **meta,
        "policy": "platform_unverified_fields_redacted",
        "fields": ["official_number", "protection_unit", "inheritors"],
        "note": FACT_CREDIBILITY_NOTE,
    }


def credibility_metadata_for_payload(value: Any, *, compact: bool = False) -> dict[str, Any]:
    """按载荷中每个非遗项目分别提取名录事实，生成真实降级元数据。

    多项目列表不会把不同项目的编号误报为冲突；只有同一项目内部出现
    多个不同编号才标 ``number_conflict``。``redacted_fields`` 反映实际
    出现并被隐去的字段（编号/保护单位/传承人）。
    """
    units = _payload_units(value)
    if not units:
        text = "\n".join(_iter_strings(value))
        facts = extract_heritage_facts(text)
        fields = [name for name, values in (
            ("official_number", facts.official_numbers),
            ("protection_unit", facts.protection_units),
            ("inheritors", facts.inheritors),
        ) if values]
        return _metadata_from_fields(
            fields, conflict=len(facts.official_numbers) > 1, compact=compact)
    numbers: set[str] = set()
    units_seen: set[str] = set()
    inheritors: set[str] = set()
    conflict = False
    for unit in units:
        facts = extract_heritage_facts("\n".join(_unit_strings(unit)))
        if len(facts.official_numbers) > 1:
            conflict = True
        numbers.update(facts.official_numbers)
        units_seen.update(facts.protection_units)
        inheritors.update(facts.inheritors)
    fields = [name for name, values in (
        ("official_number", numbers),
        ("protection_unit", units_seen),
        ("inheritors", inheritors),
    ) if values]
    return _metadata_from_fields(fields, conflict=conflict, compact=compact)


def sanitize_heritage_payload(value: Any, *, key: str | None = None,
                              compact_metadata: bool = False,
                              include_metadata: bool = True,
                              _nested: bool = False) -> Any:
    """递归降级图谱/RAG 载荷中的名录事实，并返回可 JSON 序列化的新值。

    字符串字段按字段名与文本模式处理；列表/字典保持结构。不会修改入参。
    只有顶层单个非遗项目单元（或调用方显式要求）附带 ``fact_credibility``；
    嵌套列表项/evidence 不逐条附带长说明，结果级/投影级元数据由调用方
    统一提供（避免每条重复挤占上下文，也不改变原始文本恢复结构）。
    """
    if isinstance(value, Mapping):
        meta = None
        if include_metadata and not _nested and _is_heritage_unit(value):
            meta = credibility_metadata_for_payload(
                value, compact=compact_metadata)
        result: dict[str, Any] = {}
        for item_key, item_value in value.items():
            key_text = str(item_key)
            if key_text in {"fact_credibility"}:
                continue
            if key_text in _WHOLE_VALUE_KEYS and isinstance(item_value, (str, list, tuple)):
                placeholder = {
                    "official_number": UNVERIFIED_NUMBER_PLACEHOLDER,
                    "project_number": UNVERIFIED_NUMBER_PLACEHOLDER,
                    "heritage_number": UNVERIFIED_NUMBER_PLACEHOLDER,
                    "protection_unit": UNVERIFIED_PROTECTION_PLACEHOLDER,
                    "inheritors": UNVERIFIED_INHERITORS_PLACEHOLDER,
                }[key_text]
                result[key_text] = placeholder
                continue
            result[key_text] = sanitize_heritage_payload(
                item_value, key=key_text, compact_metadata=compact_metadata,
                include_metadata=include_metadata, _nested=True)
        if meta is not None:
            result["fact_credibility"] = meta
        return result
    if isinstance(value, (list, tuple)):
        return [sanitize_heritage_payload(
            item, key=key, compact_metadata=compact_metadata,
            include_metadata=include_metadata, _nested=True)
            for item in value]
    if isinstance(value, str):
        if key in _WHOLE_VALUE_KEYS:
            placeholder = {
                "official_number": UNVERIFIED_NUMBER_PLACEHOLDER,
                "project_number": UNVERIFIED_NUMBER_PLACEHOLDER,
                "heritage_number": UNVERIFIED_NUMBER_PLACEHOLDER,
                "protection_unit": UNVERIFIED_PROTECTION_PLACEHOLDER,
                "inheritors": UNVERIFIED_INHERITORS_PLACEHOLDER,
            }[key]
            return placeholder
        return sanitize_heritage_text(value)
    return value


#: 紧凑投影说明：每条研究记录都带完整长说明会挤占分页/上下文预算；
#: 列表/投影层用短说明，完整核实指引留在工具返回的 verification_note。
FACT_CREDIBILITY_SHORT_NOTE = "平台未核验名录值已隐去，需查官方来源核实。"


def credibility_metadata(text: str = "", *, compact: bool = False) -> dict[str, Any]:
    """统一的可信度元数据；``text`` 可提供冲突检测依据。"""
    if text:
        meta = _credibility_meta_for_text(text)
        return _metadata_from_fields(
            list(meta["redacted_fields"]),
            conflict=bool(meta["number_conflict"]), compact=compact)
    return _metadata_from_fields([], conflict=False, compact=compact)
