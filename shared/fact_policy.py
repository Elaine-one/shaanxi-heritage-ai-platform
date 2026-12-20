# -*- coding: utf-8 -*-
"""非遗名录事实的字段级核验与展示策略（后端与 Agent 共用，纯规则）。

设计边界：

- 默认所有平台资料按 ``unverified`` 处理：模型可见文本、API 返回与报告
  中的未核验具体值被明确占位，不把猜测或冲突值当成确定事实；
- 私有核验注册表（仓库外 JSON，通过环境变量
  ``HERITAGE_VERIFICATION_REGISTRY`` 或显式参数注入）只记录经官方来源
  核验的字段、来源与查询日期；已核验字段正常展示，冲突字段以官方值
  纠正展示或降级占位；
- 不修改业务数据库、不修改原始语料；策略只作用于展示/投影/模型消费边界；
- 不硬编码具体项目或正确值；全部具体事实来自注册表数据。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "FACT_CREDIBILITY_NOTE",
    "FACT_CREDIBILITY_SHORT_NOTE",
    "UNVERIFIED_NUMBER_PLACEHOLDER",
    "UNVERIFIED_PROTECTION_PLACEHOLDER",
    "UNVERIFIED_INHERITORS_PLACEHOLDER",
    "UNVERIFIED_HEALTH_PLACEHOLDER",
    "UNVERIFIED_ORIGIN_PLACEHOLDER",
    "UNVERIFIED_IDENTITY_PLACEHOLDER",
    "SUPPORTED_FIELDS",
    "IDENTITY_FIELDS",
    "FieldVerification",
    "ProjectVerification",
    "VerificationRegistry",
    "normalize_roman_number",
    "extract_heritage_facts",
    "sanitize_heritage_text",
    "sanitize_heritage_evidence_text",
    "project_graph_people",
    "sanitize_heritage_payload",
    "sanitize_heritage_record",
    "credibility_metadata",
    "credibility_metadata_for_payload",
    "load_registry",
    "clear_registry_cache",
]

FACT_CREDIBILITY_NOTE = (
    "项目编号、保护单位、代表性传承人、健康功效与起源年代等按字段核验，已核验值可注明来源引用。"
    "为避免把错误或冲突值当成确定事实，未核验具体值已隐去。"
    "需要引用时请用 internet_search/fetch_webpage 查 ihchina.cn 或政府/文旅官方来源，"
    "并注明来源与查询日期；不要凭模型记忆补全。"
)
FACT_CREDIBILITY_SHORT_NOTE = "平台未核验名录值已隐去，需查官方来源核实。"
FACT_CREDIBILITY_VERIFIED_NOTE = "相关字段已按核验记录展示；来源与核验日期见 sources。"
FACT_CREDIBILITY_CONFLICT_NOTE = (
    "部分平台原值与官方核验记录不一致；冲突字段已按官方值展示（平台原值不再展示），"
    "来源与核验日期见 sources。"
)

UNVERIFIED_NUMBER_PLACEHOLDER = "〔项目编号平台资料未核验，具体值暂不展示〕"
UNVERIFIED_PROTECTION_PLACEHOLDER = "〔保护单位平台资料未核验，具体值暂不展示〕"
UNVERIFIED_INHERITORS_PLACEHOLDER = "〔代表性传承人平台资料未核验，具体名单暂不展示〕"
UNVERIFIED_HEALTH_PLACEHOLDER = "〔健康功效/疗效说法平台资料未核验，具体表述暂不展示〕"
UNVERIFIED_ORIGIN_PLACEHOLDER = "〔起源年代平台资料未核验，具体表述暂不展示〕"
UNVERIFIED_IDENTITY_PLACEHOLDER = "〔平台资料与官方记录不一致，待核实〕"

SUPPORTED_FIELDS: tuple[str, ...] = (
    "official_number",
    "protection_unit",
    "inheritors",
    "health_claims",
    "origin_era",
)
IDENTITY_FIELDS: tuple[str, ...] = (
    "official_name",
    "level",
    "batch",
    "category",
    "region",
)

_ROMAN_MAP = str.maketrans({
    "Ⅰ": "I", "Ⅱ": "II", "Ⅲ": "III", "Ⅳ": "IV", "Ⅴ": "V",
    "Ⅵ": "VI", "Ⅶ": "VII", "Ⅷ": "VIII", "Ⅸ": "IX", "Ⅹ": "X",
    "Ⅺ": "XI", "Ⅻ": "XII",
})
_ROMAN_ORDERED = r"(?:XII|XI|IX|VIII|VII|VI|IV|V|III|II|I|X|Ⅻ|Ⅺ|Ⅹ|Ⅸ|Ⅷ|Ⅶ|Ⅵ|Ⅴ|Ⅳ|Ⅲ|Ⅱ|Ⅰ)"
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
# 括号与常见句读都作为值边界，避免把 ） 后的其他传承人或后续文本吞进占位。
_PROTECTION = re.compile(
    r"(?P<prefix>保护单位\s*[:：为是]?\s*)(?P<value>[^\n；;，,。.)）]+)"
)
_INHERITORS = re.compile(
    r"(?P<prefix>(?:代表性传承人|项目传承人|传承人名单)\s*(?:包括|有|为|是)?\s*[:：]?\s*"
    r"|(?:国家级|省级|市级|县级)传承人\s*[:：]?\s*"
    r"|传承人\s*[:：]\s*)"
    r"(?P<value>[^\n；;。，,()（）.)）]+)"
)
# 语料小节标题【传承人】后的整行名单：用于 RAG chunk 等没有结构化字段的场景。
_INHERITOR_SECTION = re.compile(
    r"(?P<prefix>【(?:代表性)?传承人】)(?P<value>[^\n]*)"
)
UNVERIFIED_INHERITOR_NAME_PLACEHOLDER = "〔人名未核验〕"
# 常见姓氏用于从结构化名单字段中识别姓名；只作为“可能为人名”的边界，
# 最终仍以字段核验状态决定是否展示。
_NAME_SURNAME_CHARS = (
    "赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜戚谢邹喻柏水窦章"
    "云苏潘葛奚范彭郎鲁韦昌马苗凤花方俞任袁柳酆鲍史唐费廉岑薛雷贺倪汤滕殷罗毕郝邬安常"
    "乐于时傅皮卞齐康伍余元卜顾孟平黄和穆萧尹姚邵湛汪祁毛禹狄米贝明臧计伏成戴谈宋茅庞"
    "熊纪舒屈项祝董梁杜阮蓝闵席季麻强贾路娄危江童颜郭梅盛林刁钟徐邱骆高夏蔡田樊胡凌霍"
    "虞万支柯昝管卢莫经房裘缪干解应宗丁宣贲邓郁单杭洪包诸左石崔吉钮龚程嵇邢滑裴陆荣翁"
    "荀羊於惠甄曲家封芮羿储靳汲邴糜松井段富巫乌焦巴弓牧隗山谷车侯宓蓬全郗班仰秋仲伊宫"
    "宁仇栾暴甘钭厉戎祖武符刘景詹束龙叶幸司韶郜黎蓟薄印宿白怀蒲邰从鄂索咸籍赖卓蔺屠蒙"
    "池乔阴郁胥能苍双闻莘党翟谭贡劳逄姬申扶堵冉宰郦雍却璩桑桂濮牛寿通边扈燕冀郏浦尚农"
    "温别庄晏柴瞿阎充慕连茹习宦艾鱼容向古易慎戈廖庾终暨居衡步都耿满弘匡国文寇广禄阙东"
    "欧殳沃利蔚越夔隆师巩厍聂晁勾敖融冷訾辛阚那简饶空曾毋沙乜养鞠须丰巢关蒯相查后荆红"
    "游竺权逯盖益桓公雒缤寻肖"
)
_INHERITOR_NAME_STOP_SUFFIXES = frozenset("为是在的了等路村社班营庄寨县区市镇街巷户族鼓钗记传曲戏剧目会")
_INHERITOR_NAME_STOPWORDS = frozenset({
    "文旅", "扶持", "余人", "余名", "余种", "万元", "亿元", "余万人", "公里",
    "平方米", "毫米", "千克", "从业", "从艺", "从艺者", "融合",
    "融合提", "国家级", "省级", "市级", "县级", "传承", "保护", "发展", "建设",
    "管理", "服务", "活动", "工作", "计划", "项目", "政策", "措施", "体系",
    "队伍", "人才", "培训", "教学", "展示", "交流", "宣传", "推广", "创新",
    "研究", "调查", "记录", "整理", "出版", "演出", "表演", "制作", "技艺",
    "工艺", "文化", "产业", "单位", "基地", "中心", "博物馆", "工作室", "学校",
    "学院", "协会", "公司", "工坊", "传承人", "代表性",
})


def _valid_inheritor_name(name: str) -> bool:
    return bool(name) and name not in _INHERITOR_NAME_STOPWORDS and (
        name[-1] not in _INHERITOR_NAME_STOP_SUFFIXES
    )


def _extract_inheritor_names(value: Any) -> tuple[str, ...]:
    """从结构化传承人字段提取姓名候选（只用于文本降级，不改变字段值）。

    只认条目开头或紧邻括号的姓名，避免把正文中的材料/器物词（如“牛皮、
    麻绳”）误当成人名。
    """
    if isinstance(value, (list, tuple)):
        text = "\n".join(str(item) for item in value if str(item or "").strip())
    elif isinstance(value, str):
        text = value
    else:
        return ()
    names: list[str] = []
    for part in re.split(r"[;；\n]", text):
        part = part.strip()
        if not part:
            continue
        stripped = re.sub(
            r"^(?:早期|当代|另有|以及|其中|现有|现存)?(?:代表性)?(?:传承人|传人)?\s*[:：]?\s*",
            "", part,
        )
        leading = re.match(
            rf"^[{_NAME_SURNAME_CHARS}][\u4e00-\u9fa5]{{1,2}}"
            rf"(?:[、，,][{_NAME_SURNAME_CHARS}][\u4e00-\u9fa5]{{1,2}})*"
            rf"(?=[（(、，,;；\n]|等|$)",
            stripped,
        )
        if leading:
            names.extend(re.split(r"[、，,]", leading.group(0)))
        names.extend(
            match.group(1)
            for match in re.finditer(
                rf"(?<![\u4e00-\u9fa5])([{_NAME_SURNAME_CHARS}][\u4e00-\u9fa5]{{1,2}})(?=[（(])",
                part,
            )
        )
    # 叙述式名单：“第一代(1921-1947年生):马有弟、马孝娃…”等。
    for match in re.finditer(
        r"(?:第[一二三四五六七八九十百0-9]+代|传承人|传人)[^:：\n]{0,24}[:：]\s*([^\n。；;]+)",
        text,
    ):
        for token in re.split(r"[、，,]", match.group(1)):
            name = re.match(
                rf"^\s*([{_NAME_SURNAME_CHARS}][\u4e00-\u9fa5]{{1,2}})", token,
            )
            if name:
                names.append(name.group(1))
    cleaned: list[str] = []
    for name in names:
        if not _valid_inheritor_name(name):
            continue
        cleaned.append(name)
    return tuple(dict.fromkeys(cleaned))


def _redact_inheritor_names(text: str, names: tuple[str, ...] = ()) -> str:
    candidates = set(names)
    for name in sorted(candidates, key=len, reverse=True):
        if name:
            text = text.replace(name, UNVERIFIED_INHERITOR_NAME_PLACEHOLDER)
    return text


_HEALTH_CLAIM = re.compile(
    r"(?:有效率|治愈率|显效率|缓解率|改善率|"
    r"降(?:低)?(?:血压|血糖|血脂)|"
    r"治疗|治愈|疗效|药用价值|保健功效|防癌|抗癌|增强免疫|"
    r"润肠通便|化痰|止咳|消炎|降火|排毒|养颜|延年益寿|"
    r"健脾|养胃|补血|明目|补肾|润肺|安神|助消化|增强体质|"
    r"抗衰老|祛湿|清热解毒|调理|养生)"
)
_ORIGIN_CLAIM = re.compile(
    r"(?:(?:起源|发源|始创|创始|创烧|始于|源于|盛于|兴于|起于|发轫于|滥觞于|"
    r"可追溯至|追溯至|兴起|兴盛|成熟|鼎盛|形成|诞生|产生)(?:于|自|在)?[^，。；;\n]{0,24}"
    r"(?:朝|代|时期|年间|时代|世纪|唐宋|明清|秦汉|隋唐|宋元|元明|年前|多年历史|[一二三四五六七八九十百千万两]+余?年)|"
    r"(?:在|于)?(?:上古|夏|商|周|西周|东周|秦|汉|西汉|东汉|三国|晋|南北朝|隋|唐|五代|宋|元|明|清|民国|当代)[朝代]?"
    r"[^，。；;\n]{0,12}(?:鼎盛|兴盛|成熟|兴起|创始|起源|始于|源于)|"
    r"(?:传承|传自)[^，。；;\n]{0,12}(?:唐|宋|元|明|清|秦汉|隋唐|宋元|元明)(?:代|朝|时期)?|"
    r"(?:距今|已有)\s*(?:\d+|[一二三四五六七八九十百千万两]+)\s*(?:余)?\s*(?:年|多年)(?:历史|之久)?)"
)
# 只把明确的传闻归因词视为免责；裸“传说”常是专名/名词（如“牛郎织女传说”），
# 不能因为出现该词就放过具体的年代断言。
_HEDGE = re.compile(r"(?:据传|相传|一说|或说|有待|尚无|未证实|可能)")

_WHOLE_VALUE_KEYS = frozenset({
    "official_number", "project_number", "heritage_number",
    "protection_unit", "inheritors",
})
_WHOLE_KEY_TO_FIELD = {
    "official_number": "official_number",
    "project_number": "official_number",
    "heritage_number": "official_number",
    "protection_unit": "protection_unit",
    "inheritors": "inheritors",
}
_FIELD_PLACEHOLDERS = {
    "official_number": UNVERIFIED_NUMBER_PLACEHOLDER,
    "protection_unit": UNVERIFIED_PROTECTION_PLACEHOLDER,
    "inheritors": UNVERIFIED_INHERITORS_PLACEHOLDER,
    "health_claims": UNVERIFIED_HEALTH_PLACEHOLDER,
    "origin_era": UNVERIFIED_ORIGIN_PLACEHOLDER,
}


@dataclass(frozen=True)
class FieldVerification:
    """单个字段的核验状态。"""

    status: str = "unverified"
    canonical: str | None = None
    accepted: tuple[str, ...] = ()
    observed: tuple[str, ...] = ()
    source: Any = None
    note: str = ""

    def accepts(self, value: str) -> bool:
        normalized = normalize_fact_value(value)
        candidates = {normalize_fact_value(v) for v in self.accepted}
        if self.canonical:
            candidates.add(normalize_fact_value(self.canonical))
        return normalized in candidates


@dataclass(frozen=True)
class ProjectVerification:
    heritage_id: str
    fields: Mapping[str, FieldVerification] = field(default_factory=dict)
    identity: Mapping[str, FieldVerification] = field(default_factory=dict)
    #: 非事实字段：仅用于展示脱敏的已知传承人姓名清单（来自结构化 inheritors）。
    inheritor_names: tuple[str, ...] = ()

    def field(self, name: str) -> FieldVerification:
        return self.fields.get(name, FieldVerification())


@dataclass(frozen=True)
class VerificationRegistry:
    projects: Mapping[str, ProjectVerification] = field(default_factory=dict)
    version: str = ""
    path: str = ""

    def project(self, heritage_id: str | None) -> ProjectVerification | None:
        key = normalize_heritage_id(heritage_id)
        return self.projects.get(key) if key else None

    def field(self, heritage_id: str | None, name: str) -> FieldVerification:
        project = self.project(heritage_id)
        return project.field(name) if project else FieldVerification()


_EMPTY_REGISTRY = VerificationRegistry()
_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[str, float, int], VerificationRegistry] = {}
_WARNED_MISSING_REGISTRIES: set[str] = set()


def normalize_heritage_id(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    if text.isdigit():
        return f"heritage-{text}"
    if text.startswith("heritage-"):
        suffix = text.removeprefix("heritage-")
        return f"heritage-{suffix}" if suffix.isdigit() else text
    return text


def normalize_fact_value(value: Any) -> str:
    text = str(value or "").strip()
    text = text.translate(_ROMAN_MAP)
    text = re.sub(rf"\s*{_DASH}\s*", "-", text)
    return re.sub(r"\s+", "", text).upper()


def normalize_roman_number(value: str) -> str:
    """规范化罗马数字编号（Unicode/ASCII 与各种破折号统一为 ``VIII-1``）。"""
    return normalize_fact_value(value)


def _normalize_status(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"verified", "conflict", "unverified"}:
        return text
    if text in {"ok", "confirmed", "correct"}:
        return "verified"
    if text in {"mismatch", "contradict"}:
        return "conflict"
    return "unverified"


def _tuple_text(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip() for item in value if str(item or "").strip())
    return ()


def _parse_field(raw: Any) -> FieldVerification:
    if raw is None:
        return FieldVerification()
    if isinstance(raw, str):
        return FieldVerification(status="verified", canonical=raw.strip(), accepted=(raw.strip(),))
    if not isinstance(raw, Mapping):
        return FieldVerification()
    status = _normalize_status(raw.get("status"))
    canonical = raw.get("value") if raw.get("value") is not None else raw.get("canonical")
    canonical = str(canonical).strip() if canonical is not None else None
    accepted = _tuple_text(raw.get("accepted"))
    if status == "verified" and canonical and canonical not in accepted:
        accepted = (canonical, *accepted)
    return FieldVerification(
        status=status,
        canonical=canonical or None,
        accepted=accepted,
        observed=_tuple_text(raw.get("observed")),
        source=raw.get("source"),
        note=str(raw.get("note") or ""),
    )


def _parse_project(heritage_id: str, raw: Any) -> ProjectVerification:
    if not isinstance(raw, Mapping):
        return ProjectVerification(heritage_id)
    fields_raw = raw.get("fields") if isinstance(raw.get("fields"), Mapping) else {}
    identity_raw = raw.get("identity") if isinstance(raw.get("identity"), Mapping) else {}
    # 兼容扁平写法：未包在 fields/identity 下的受支持字段直接视为字段。
    for name in SUPPORTED_FIELDS:
        if name in raw and name not in fields_raw:
            fields_raw = {**fields_raw, name: raw[name]}
    for name in IDENTITY_FIELDS:
        if name in raw and name not in identity_raw:
            identity_raw = {**identity_raw, name: raw[name]}
    return ProjectVerification(
        heritage_id=heritage_id,
        fields={name: _parse_field(value) for name, value in fields_raw.items()},
        identity={name: _parse_field(value) for name, value in identity_raw.items()},
        inheritor_names=_tuple_text(raw.get("inheritor_names")),
    )


def registry_from_mapping(payload: Any) -> VerificationRegistry:
    if not isinstance(payload, Mapping):
        return _EMPTY_REGISTRY
    projects_raw = payload.get("projects") if isinstance(payload.get("projects"), Mapping) else payload
    projects: dict[str, ProjectVerification] = {}
    for key, value in projects_raw.items():
        normalized = normalize_heritage_id(key)
        if not normalized or not isinstance(value, Mapping):
            continue
        # 显式空字段表代表已入库但尚无核验值，损坏或无关的记录不能作为分块脱敏依据。
        if not (isinstance(value.get("fields"), Mapping) or isinstance(value.get("identity"), Mapping)
                or value.get("inheritor_names") or any(k in value for k in (*SUPPORTED_FIELDS, *IDENTITY_FIELDS))):
            continue
        projects[normalized] = _parse_project(normalized, value)
    return VerificationRegistry(
        projects=projects,
        version=str(payload.get("schema_version") or payload.get("version") or ""),
    )


def _registry_path(path: str | os.PathLike[str] | None = None) -> Path | None:
    raw = path if path is not None else os.environ.get("HERITAGE_VERIFICATION_REGISTRY")
    if not raw:
        return None
    candidate = Path(str(raw)).expanduser()
    if candidate.is_dir():
        candidate = candidate / "registry.json"
    return candidate


def load_registry(path: str | os.PathLike[str] | None = None, *,
                  strict: bool = False) -> VerificationRegistry:
    """加载私有核验注册表；缺失/损坏时默认回退为全量未核验（fail-closed）。"""
    candidate = _registry_path(path)
    if candidate is None:
        return _EMPTY_REGISTRY
    try:
        stat = candidate.stat()
        cache_key = (str(candidate.resolve()), stat.st_mtime, stat.st_size)
    except OSError:
        if strict:
            raise
        key = str(candidate)
        if key not in _WARNED_MISSING_REGISTRIES:
            _WARNED_MISSING_REGISTRIES.add(key)
            logging.getLogger(__name__).warning(
                "核验注册表不可用，按未核验降级: %s", candidate)
        return _EMPTY_REGISTRY
    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
        if cached is not None:
            return cached
    try:
        payload = json.loads(candidate.read_text(encoding="utf-8"))
        registry = registry_from_mapping(payload)
        registry = VerificationRegistry(
            projects=registry.projects, version=registry.version,
            path=str(candidate),
        )
    except Exception:
        if strict:
            raise
        registry = _EMPTY_REGISTRY
    with _CACHE_LOCK:
        _CACHE.clear()
        _CACHE[cache_key] = registry
    return registry


def clear_registry_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _resolve_registry(registry: VerificationRegistry | Mapping | None) -> VerificationRegistry:
    if isinstance(registry, VerificationRegistry):
        return registry
    if isinstance(registry, Mapping):
        return registry_from_mapping(registry)
    return load_registry()


@dataclass(frozen=True)
class HeritageFactExtraction:
    official_numbers: tuple[str, ...] = ()
    protection_units: tuple[str, ...] = ()
    inheritors: tuple[str, ...] = ()
    health_claims: bool = False
    origin_claims: bool = False


def _dedupe(values):
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return tuple(result)


def extract_heritage_facts(text: str) -> HeritageFactExtraction:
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
    health = any(
        _HEALTH_CLAIM.search(sentence) and not _HEDGE.search(sentence)
        for sentence in _sentences(source)
    )
    origin = any(
        _ORIGIN_CLAIM.search(sentence) and not _HEDGE.search(sentence)
        for sentence in _sentences(source)
    )
    return HeritageFactExtraction(
        official_numbers=_dedupe(numbers),
        protection_units=_dedupe(units),
        inheritors=_dedupe(inheritors),
        health_claims=health,
        origin_claims=origin,
    )


def _sentences(text: str) -> list[str]:
    if not text:
        return []
    parts = re.split(r"(?<=[。；;！？!?\n])", text)
    return [part for part in parts if part]


def _restore_sentinels(text: str, sentinels: Mapping[str, str]) -> str:
    for token, placeholder in sentinels.items():
        text = text.replace(token, placeholder)
    return text


def _protect_placeholders(text: str) -> tuple[str, dict[str, str]]:
    sentinels: dict[str, str] = {}
    for index, placeholder in enumerate((
        UNVERIFIED_NUMBER_PLACEHOLDER,
        UNVERIFIED_PROTECTION_PLACEHOLDER,
        UNVERIFIED_INHERITORS_PLACEHOLDER,
        UNVERIFIED_HEALTH_PLACEHOLDER,
        UNVERIFIED_ORIGIN_PLACEHOLDER,
        UNVERIFIED_IDENTITY_PLACEHOLDER,
    )):
        if placeholder in text:
            token = f"\x00FACT{index}\x00"
            text = text.replace(placeholder, token)
            sentinels[token] = placeholder
    return text, sentinels


def _redact_sentences(text: str, pattern: re.Pattern, placeholder: str) -> str:
    def replace_sentence(match: re.Match) -> str:
        sentence = match.group(0)
        if not pattern.search(sentence) or _HEDGE.search(sentence):
            return sentence
        newline = "\n" if sentence.endswith("\n") else ""
        stripped = sentence[:-1] if newline else sentence
        suffix = stripped[-1] if stripped and stripped[-1] in "。；;！？!?" else ""
        return placeholder + suffix + newline

    return re.sub(r"[^。；;！？!?\n]+[。；;！？!?]?\n?", replace_sentence, text)


def _field_state(project: ProjectVerification | None, name: str) -> FieldVerification:
    return project.field(name) if project else FieldVerification()


# 仅匹配语料身份栏，不改写叙述中的“级别”等普通词语。
_IDENTITY_LABELS = {"级别": "level", "类别": "category", "地区": "region", "批次": "batch"}
_IDENTITY_CELL = re.compile(
    r"(?m)(?P<prefix>(?:^|[｜|])[ \t]*(?P<label>级别|类别|地区|批次)[：:][ \t]*)[^\r\n｜|]*"
)


def sanitize_heritage_evidence_text(text: str, *, heritage_id: Any, provenance: Mapping,
                                    registry: VerificationRegistry | Mapping | None = None) -> str:
    """规范库续块可能从人名中间开始，缺少对应项目的核验记录时仅保留标准表头。"""
    reg = _resolve_registry(registry)
    project = reg.project(heritage_id)
    chunk_id = str(provenance.get("chunk_id") or "")
    if re.fullmatch(r"heritage-\d+::c\d+", chunk_id) and project is None:
        header = re.match(
            r"\A《[^《》\r\n]+》\r?\n级别：[^\r\n｜]+｜类别：[^\r\n｜]+｜地区：[^\r\n｜]+｜批次：[^\r\n]+",
            text,
        )
        text = (header[0] + "\n" if header else "") + "〔缺少项目核验记录，原文可能包含未核验人名，已隐去〕"
    return sanitize_heritage_text(text, heritage_id=heritage_id, registry=reg)


def sanitize_heritage_text(text: Any, *, status: str = "unverified",
                           heritage_id: Any = None,
                           registry: VerificationRegistry | Mapping | None = None,
                           fields: tuple[str, ...] | None = None,
                           known_inheritors: tuple[str, ...] = ()) -> Any:
    """把模型可见文本中的未核验/冲突具体值替换为占位或官方核验值。

    - 未核验字段：替换为明确占位；
    - 冲突且注册表提供官方值：替换为官方值（不展示错误旧值）；
    - 已核验字段：原样保留；
    - 保留括号与句读结构，重复调用幂等。
    """
    if not isinstance(text, str) or not text:
        return text
    if status == "verified":
        return text
    reg = _resolve_registry(registry)
    project = reg.project(heritage_id)
    allowed = set(fields) if fields is not None else set(SUPPORTED_FIELDS)
    if project and project.identity:
        identity: dict[str, Any] = {}
        _apply_identity_policy(identity, project)

        def replace_cell(match: re.Match) -> str:
            value = identity.get(_IDENTITY_LABELS[match["label"]])
            return match["prefix"] + value if value else match[0]

        text = _IDENTITY_CELL.sub(replace_cell, text)
    result, sentinels = _protect_placeholders(text)

    def state(name: str) -> FieldVerification:
        return _field_state(project, name) if name in allowed else FieldVerification()

    health = state("health_claims")
    if health.status != "verified":
        result = _redact_sentences(result, _HEALTH_CLAIM, UNVERIFIED_HEALTH_PLACEHOLDER)
    origin = state("origin_era")
    if origin.status != "verified":
        result = _redact_sentences(result, _ORIGIN_CLAIM, UNVERIFIED_ORIGIN_PLACEHOLDER)

    number = state("official_number")

    def number_display(raw: str) -> str:
        if number.status == "verified":
            if number.accepts(raw):
                return raw
            if number.canonical:
                return number.canonical
            return UNVERIFIED_NUMBER_PLACEHOLDER
        if number.status == "conflict" and number.canonical:
            return number.canonical
        return UNVERIFIED_NUMBER_PLACEHOLDER

    result = _LABELED_NUMBER.sub(
        lambda match: match.group("prefix") + number_display(match.group("value")),
        result,
    )
    result = _STANDALONE_NUMBER.sub(
        lambda match: number_display(match.group(0)), result,
    )

    protection = state("protection_unit")

    def protection_display(raw: str) -> str:
        raw = raw.strip()
        if protection.status == "verified":
            if protection.accepts(raw):
                return raw
            if protection.canonical:
                return protection.canonical
            return UNVERIFIED_PROTECTION_PLACEHOLDER
        if protection.status == "conflict" and protection.canonical:
            return protection.canonical
        return UNVERIFIED_PROTECTION_PLACEHOLDER

    result = _PROTECTION.sub(
        lambda match: match.group("prefix") + protection_display(match.group("value")),
        result,
    )

    inheritors = state("inheritors")

    def inheritors_display(raw: str) -> str:
        raw = raw.strip()
        if inheritors.status == "verified":
            if inheritors.accepts(raw) or any(
                accepted and (accepted in raw or raw in accepted)
                for accepted in inheritors.accepted
            ):
                return raw
            if inheritors.canonical:
                return inheritors.canonical
            return UNVERIFIED_INHERITORS_PLACEHOLDER
        if inheritors.status == "conflict" and inheritors.canonical:
            return inheritors.canonical
        return UNVERIFIED_INHERITORS_PLACEHOLDER

    result = _INHERITORS.sub(
        lambda match: match.group("prefix") + inheritors_display(match.group("value")),
        result,
    )
    if inheritors.status != "verified":
        # 未核验传承人名单必须 fail-closed：RAG chunk 的【传承人】小节
        # 可能使用任意叙述格式，不能依赖姓名抽取是否完整，整段按字段
        # 策略替换为占位/官方核验值。
        result = _INHERITOR_SECTION.sub(
            lambda match: match.group("prefix") + inheritors_display(match.group("value")),
            result,
        )
        result = _redact_inheritor_names(
            result,
            tuple(dict.fromkeys((*known_inheritors, *(project.inheritor_names if project else ())))),
        )
    return _restore_sentinels(result, sentinels)


def _unit_heritage_id(value: Mapping[str, Any]) -> str:
    raw = value.get("heritage_id")
    if raw is None and isinstance(value.get("id"), (int, str)):
        raw = value.get("id")
    return normalize_heritage_id(raw)


def _is_heritage_unit(value: Any) -> bool:
    return isinstance(value, Mapping) and (
        "heritage_id" in value or "name" in value
    )


def _iter_strings(value: Any):
    if isinstance(value, Mapping):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_strings(item)
    elif isinstance(value, str):
        yield value


def _unit_strings(unit: Mapping[str, Any]):
    for item_key, item_value in unit.items():
        if str(item_key) in {"fact_credibility", "identity_verification"}:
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


def _metadata_from_fields(fields: list[str], *, conflict: bool, compact: bool,
                          verified_fields: list[str] | None = None,
                          conflict_fields: list[str] | None = None,
                          unverified_fields: list[str] | None = None,
                          sources: Mapping[str, Any] | None = None,
                          identity: Mapping[str, Any] | None = None,
                          verified_values: Mapping[str, Any] | None = None,
                          identity_verified: bool = False,
                          identity_conflict: bool = False) -> dict[str, Any]:
    verified_fields = list(verified_fields or [])
    conflict_fields = list(conflict_fields or [])
    unverified_fields = list(unverified_fields or [])
    conflict = bool(conflict or conflict_fields or identity_conflict)
    has_verified = bool(verified_fields or identity_verified)
    if conflict:
        status = "conflict"
    elif has_verified and (unverified_fields or fields):
        status = "partial"
    elif has_verified:
        status = "verified"
    else:
        status = "unverified"
    meta: dict[str, Any] = {
        "status": status,
        "number_conflict": (
            "official_number" in conflict_fields if conflict_fields else bool(conflict)
        ),
        "redacted_fields": list(fields),
        "verified_fields": verified_fields,
        "conflict_fields": conflict_fields,
        "unverified_fields": unverified_fields,
    }
    if identity:
        meta["identity"] = dict(identity)
        meta["identity_conflict_fields"] = [
            name for name, value in identity.items()
            if isinstance(value, Mapping) and value.get("status") == "conflict"
        ]
    if verified_values:
        meta["verified_values"] = dict(verified_values)
    if sources:
        meta["sources"] = dict(sources)
    if compact:
        meta.update({
            "policy": "platform_unverified_fields_redacted",
            "note": (
                FACT_CREDIBILITY_CONFLICT_NOTE if status == "conflict"
                else FACT_CREDIBILITY_VERIFIED_NOTE if status == "verified"
                else FACT_CREDIBILITY_SHORT_NOTE
            ),
        })
    else:
        meta.update({
            "policy": "platform_unverified_fields_redacted",
            "fields": list(SUPPORTED_FIELDS),
            "note": (
                FACT_CREDIBILITY_CONFLICT_NOTE if status == "conflict"
                else FACT_CREDIBILITY_VERIFIED_NOTE if status == "verified"
                else FACT_CREDIBILITY_NOTE
            ),
        })
    return meta


def project_graph_people(rows: list, *, mode: str, heritage_id: Any,
                         registry: VerificationRegistry | Mapping | None = None) -> dict[str, Any]:
    """人物姓名只按当前项目的已核验值放行。师承边、个人级别和生平没有独立核验字段。"""
    unit_id = normalize_heritage_id(heritage_id)
    state = _resolve_registry(registry).field(unit_id, "inheritors")
    items = []
    if mode == "inheritors" and state.status == "verified":
        for row in rows:
            name = row.get("name") if isinstance(row, Mapping) else None
            if isinstance(name, str) and name.strip() and state.accepts(name):
                items.append({"name": name.strip()})
    hidden = ["inheritors"] if len(items) < len(rows) else []
    if rows and mode == "lineage":
        hidden.append("lineage")
    meta = _metadata_from_fields(
        hidden, conflict=False, compact=True, unverified_fields=hidden,
        verified_fields=["inheritors"] if items else [],
        verified_values={"inheritors": [item["name"] for item in items]} if items else None,
        sources={"inheritors": state.source} if items and state.source else None,
    )
    return {"ok": True, "mode": mode, "heritage_id": unit_id, "source": "heritage_knowledge_graph",
            "items": items, "count": len(items), "fact_credibility": meta,
            "verification_note": "仅展示本项目已核验的传承人姓名。未核验的个人资料与师承关系已隐去，不能据此推断不存在。"}


def _identity_meta(project: ProjectVerification | None) -> tuple[dict[str, Any], dict[str, Any]]:
    if project is None:
        return {}, {}
    identity: dict[str, Any] = {}
    sources: dict[str, Any] = {}
    for name, state in project.identity.items():
        if state.status == "unverified" and not state.canonical:
            continue
        identity[name] = {
            "status": state.status,
            **({"value": state.canonical} if state.canonical else {}),
            # 冲突说明可能逐字包含平台旧值，只在私有注册表保留原文。
            **({"note": state.note} if state.note and state.status != "conflict" else {}),
        }
        if state.source is not None:
            sources[f"identity.{name}"] = state.source
    return identity, sources


def _existing_credibility(unit: Mapping[str, Any]) -> dict[str, Any] | None:
    """已降级载荷再次清洗时沿用原元数据，避免从占位文本重算导致状态翻转。"""
    meta = unit.get("fact_credibility")
    if isinstance(meta, Mapping) and str(meta.get("status") or "") in {
        "verified", "partial", "conflict", "unverified",
    }:
        return dict(meta)
    return None


def _unit_metadata(unit: Mapping[str, Any], registry: VerificationRegistry) -> dict[str, Any]:
    existing = _existing_credibility(unit)
    if existing is not None:
        return existing
    heritage_id = _unit_heritage_id(unit)
    project = registry.project(heritage_id)
    raw_text = "\n".join(_unit_strings(unit))
    facts = extract_heritage_facts(raw_text)
    redacted: list[str] = []
    verified: list[str] = []
    conflict_fields: list[str] = []
    unverified: list[str] = []
    sources: dict[str, Any] = {}
    verified_values: dict[str, Any] = {}

    def classify(name: str, present: bool, raw_values: tuple[str, ...] = ()) -> None:
        if not present:
            return
        state = _field_state(project, name)
        normalized = [normalize_fact_value(v) for v in raw_values if str(v or "").strip()]
        unique_raw = list(dict.fromkeys(normalized))
        internal_conflict = len(unique_raw) > 1 and not (
            state.status == "verified" and all(state.accepts(v) for v in unique_raw)
        )
        mismatched_verified = (
            state.status == "verified" and unique_raw
            and not all(state.accepts(v) for v in unique_raw)
        )
        if state.status == "verified" and not internal_conflict and not mismatched_verified:
            verified.append(name)
            if state.canonical:
                verified_values[name] = state.canonical
            elif raw_values:
                verified_values[name] = list(raw_values)
            if state.source is not None:
                sources[name] = state.source
        elif state.status == "conflict" or internal_conflict or mismatched_verified:
            conflict_fields.append(name)
            redacted.append(name)
            if state.canonical:
                verified_values[name] = state.canonical
            if state.source is not None:
                sources[name] = state.source
        else:
            unverified.append(name)
            redacted.append(name)

    # 整值字段：字段名本身就是断言，不能因为正文提取不到而漏报。
    for key, field_name in _WHOLE_KEY_TO_FIELD.items():
        value = unit.get(key)
        present = bool(value) and not (
            isinstance(value, str) and value.strip() in {
                UNVERIFIED_NUMBER_PLACEHOLDER, UNVERIFIED_PROTECTION_PLACEHOLDER,
                UNVERIFIED_INHERITORS_PLACEHOLDER,
            }
        )
        raw_values = tuple(value) if isinstance(value, (list, tuple)) else ((value,) if isinstance(value, str) else ())
        if present:
            classify(field_name, True, raw_values)
        elif isinstance(value, str) and value.strip() in {
            UNVERIFIED_NUMBER_PLACEHOLDER, UNVERIFIED_PROTECTION_PLACEHOLDER,
            UNVERIFIED_INHERITORS_PLACEHOLDER,
        }:
            # 已降级载荷再次读取：保留字段元数据，避免 redacted_fields 丢失。
            classify(field_name, True)

    classify("official_number", bool(facts.official_numbers), facts.official_numbers)
    classify("protection_unit", bool(facts.protection_units), facts.protection_units)
    classify("inheritors", bool(facts.inheritors), facts.inheritors)
    classify("health_claims", facts.health_claims)
    classify("origin_era", facts.origin_claims)

    # 去重保序
    def uniq(items):
        return list(dict.fromkeys(items))

    if project is not None:
        for name in SUPPORTED_FIELDS:
            state = project.field(name)
            if state.status in {"verified", "conflict"} and state.canonical:
                verified_values.setdefault(name, state.canonical)
    identity, identity_sources = _identity_meta(project)
    sources.update(identity_sources)
    identity_verified = any(v.get("status") == "verified" for v in identity.values())
    identity_conflict = any(v.get("status") == "conflict" for v in identity.values())
    meta = _metadata_from_fields(
        uniq(redacted), conflict=bool(conflict_fields or identity_conflict), compact=False,
        verified_fields=uniq(verified), conflict_fields=uniq(conflict_fields),
        unverified_fields=uniq(unverified), sources=sources or None,
        identity=identity or None, verified_values=verified_values or None,
        identity_verified=identity_verified, identity_conflict=identity_conflict,
    )
    return meta


def credibility_metadata_for_payload(value: Any, *, compact: bool = False,
                                     registry: VerificationRegistry | Mapping | None = None) -> dict[str, Any]:
    reg = _resolve_registry(registry)
    units = _payload_units(value)
    if not units:
        text = "\n".join(_iter_strings(value))
        facts = extract_heritage_facts(text)
        fields: list[str] = []
        verified: list[str] = []
        conflict_fields: list[str] = []
        unverified: list[str] = []
        for name, present in (
            ("official_number", bool(facts.official_numbers)),
            ("protection_unit", bool(facts.protection_units)),
            ("inheritors", bool(facts.inheritors)),
            ("health_claims", facts.health_claims),
            ("origin_era", facts.origin_claims),
        ):
            if not present:
                continue
            fields.append(name)
            unverified.append(name)
        return _metadata_from_fields(
            fields, conflict=len(facts.official_numbers) > 1, compact=compact,
            verified_fields=verified, conflict_fields=conflict_fields,
            unverified_fields=unverified,
        )
    redacted: list[str] = []
    verified: list[str] = []
    conflict_fields: list[str] = []
    unverified: list[str] = []
    sources: dict[str, Any] = {}
    identity: dict[str, Any] = {}
    verified_values: dict[str, Any] = {}
    identity_verified = False
    identity_conflict = False
    for unit in units:
        meta = _unit_metadata(unit, reg)
        redacted.extend(meta["redacted_fields"])
        verified.extend(meta["verified_fields"])
        conflict_fields.extend(meta["conflict_fields"])
        unverified.extend(meta["unverified_fields"])
        if meta.get("sources"):
            sources.update(meta["sources"])
        if meta.get("identity"):
            identity.update(meta["identity"])
        if meta.get("verified_values"):
            verified_values.update(meta["verified_values"])
        identity_verified = identity_verified or any(
            v.get("status") == "verified" for v in (meta.get("identity") or {}).values()
        )
        identity_conflict = identity_conflict or any(
            v.get("status") == "conflict" for v in (meta.get("identity") or {}).values()
        )

    def uniq(items):
        return list(dict.fromkeys(items))

    return _metadata_from_fields(
        uniq(redacted), conflict=bool(conflict_fields or identity_conflict), compact=compact,
        verified_fields=uniq(verified), conflict_fields=uniq(conflict_fields),
        unverified_fields=uniq(unverified), sources=sources or None,
        identity=identity or None, verified_values=verified_values or None,
        identity_verified=identity_verified, identity_conflict=identity_conflict,
    )


def credibility_metadata(text: str = "", *, compact: bool = False,
                         heritage_id: Any = None,
                         registry: VerificationRegistry | Mapping | None = None) -> dict[str, Any]:
    if heritage_id is not None:
        return credibility_metadata_for_payload(
            {"heritage_id": normalize_heritage_id(heritage_id), "text": str(text or "")},
            compact=compact, registry=registry,
        )
    if text:
        facts = extract_heritage_facts(text)
        fields: list[str] = []
        for name, present in (
            ("official_number", bool(facts.official_numbers)),
            ("protection_unit", bool(facts.protection_units)),
            ("inheritors", bool(facts.inheritors)),
            ("health_claims", facts.health_claims),
            ("origin_era", facts.origin_claims),
        ):
            if present:
                fields.append(name)
        return _metadata_from_fields(
            fields, conflict=len(facts.official_numbers) > 1, compact=compact,
            unverified_fields=fields,
        )
    return _metadata_from_fields([], conflict=False, compact=compact)


def _whole_value_display(value: Any, field_name: str, project: ProjectVerification | None) -> Any:
    state = _field_state(project, field_name)
    raw = value if isinstance(value, str) else ", ".join(str(v) for v in value or ())
    if isinstance(value, str) and value.strip() in _FIELD_PLACEHOLDERS.values():
        if state.status in {"verified", "conflict"} and state.canonical:
            return state.canonical
        return value
    if state.status == "verified":
        if state.canonical and raw and not state.accepts(raw):
            return state.canonical
        return value
    if state.status == "conflict" and state.canonical:
        return state.canonical
    if state.status == "conflict":
        return _FIELD_PLACEHOLDERS[field_name]
    return _FIELD_PLACEHOLDERS[field_name]


def _apply_identity_policy(result: dict[str, Any], project: ProjectVerification | None) -> None:
    if project is None:
        return
    for name in ("level", "batch", "category", "region"):
        state = project.identity.get(name)
        if state is None:
            continue
        if state.status in {"verified", "conflict"} and state.canonical:
            result[name] = state.canonical
        elif state.status == "conflict":
            result[name] = UNVERIFIED_IDENTITY_PLACEHOLDER
    official_name = project.identity.get("official_name")
    if (official_name is not None
            and official_name.status in {"verified", "conflict"}
            and official_name.canonical):
        # 平台展示名可保留地方/产品名称，另附官方名录名称供页面与调用方核对。
        result["official_name"] = official_name.canonical


def sanitize_heritage_payload(value: Any, *, key: str | None = None,
                              compact_metadata: bool = False,
                              include_metadata: bool = True,
                              _nested: bool = False,
                              _heritage_id: str | None = None,
                              _known_inheritors: tuple[str, ...] = (),
                              registry: VerificationRegistry | Mapping | None = None) -> Any:
    """递归降级/纠正图谱、RAG、API 载荷中的名录事实，返回可序列化新值。

    只有顶层非遗项目单元附带 ``fact_credibility``；嵌套列表项由结果级元数据
    统一说明，避免重复占位说明挤占上下文。
    """
    reg = _resolve_registry(registry)
    if isinstance(value, Mapping):
        unit_id = _unit_heritage_id(value) or _heritage_id
        project = reg.project(unit_id)
        local_inheritors = (
            _extract_inheritor_names(value.get("inheritors"))
            if "inheritors" in value else ()
        )
        known_inheritors = tuple(dict.fromkeys((*_known_inheritors, *local_inheritors)))
        meta = None
        if include_metadata and not _nested and _is_heritage_unit(value):
            meta = credibility_metadata_for_payload(value, compact=compact_metadata, registry=reg)
        result: dict[str, Any] = {}
        for item_key, item_value in value.items():
            key_text = str(item_key)
            if key_text in {"fact_credibility"}:
                continue
            if (key_text == "content" and isinstance(item_value, str)
                    and isinstance(value.get("provenance"), Mapping)):
                result[key_text] = sanitize_heritage_evidence_text(
                    item_value, heritage_id=unit_id, provenance=value["provenance"], registry=reg,
                )
                continue
            if key_text in _WHOLE_VALUE_KEYS and isinstance(item_value, (str, list, tuple)):
                field_name = _WHOLE_KEY_TO_FIELD[key_text]
                result[key_text] = _whole_value_display(item_value, field_name, project)
                continue
            result[key_text] = sanitize_heritage_payload(
                item_value, key=key_text, compact_metadata=compact_metadata,
                include_metadata=include_metadata, _nested=True,
                _heritage_id=unit_id, _known_inheritors=known_inheritors, registry=reg,
            )
        if unit_id and key != "provenance" and _is_heritage_unit(result):
            _apply_identity_policy(result, project)
        if meta is not None:
            result["fact_credibility"] = meta
        return result
    if isinstance(value, (list, tuple)):
        return [sanitize_heritage_payload(
            item, key=key, compact_metadata=compact_metadata,
            include_metadata=include_metadata, _nested=True,
            _heritage_id=_heritage_id, _known_inheritors=_known_inheritors, registry=reg,
        ) for item in value]
    if isinstance(value, str):
        if key in _WHOLE_VALUE_KEYS:
            project = reg.project(_heritage_id)
            return _whole_value_display(value, _WHOLE_KEY_TO_FIELD[key], project)
        return sanitize_heritage_text(
            value, heritage_id=_heritage_id, registry=reg,
            known_inheritors=_known_inheritors,
        )
    return value


def sanitize_heritage_record(record: Mapping[str, Any], *, heritage_id: Any = None,
                             registry: VerificationRegistry | Mapping | None = None) -> dict[str, Any]:
    """Django/API 记录级策略：保留结构，应用身份与文本字段降级并附元数据。"""
    reg = _resolve_registry(registry)
    raw = dict(record)
    unit_id = normalize_heritage_id(heritage_id if heritage_id is not None else raw.get("heritage_id"))
    if not unit_id and isinstance(raw.get("id"), (int, str)):
        unit_id = normalize_heritage_id(raw.get("id"))
    project = reg.project(unit_id)
    known_inheritors = _extract_inheritor_names(raw.get("inheritors"))
    result: dict[str, Any] = {}
    for key, value in raw.items():
        key_text = str(key)
        if key_text in {"fact_credibility", "identity_verification"}:
            continue
        if key_text in _WHOLE_VALUE_KEYS and isinstance(value, (str, list, tuple)):
            result[key_text] = _whole_value_display(value, _WHOLE_KEY_TO_FIELD[key_text], project)
        elif isinstance(value, str):
            result[key_text] = sanitize_heritage_text(
                value, heritage_id=unit_id, registry=reg,
                known_inheritors=known_inheritors,
            )
        elif isinstance(value, (Mapping, list, tuple)):
            result[key_text] = sanitize_heritage_payload(
                value, include_metadata=False, _heritage_id=unit_id,
                _known_inheritors=known_inheritors, registry=reg,
            )
        else:
            result[key_text] = value
    if unit_id:
        _apply_identity_policy(result, project)
    metadata_input = dict(raw)
    if unit_id:
        metadata_input["heritage_id"] = unit_id
    result["fact_credibility"] = credibility_metadata_for_payload(
        metadata_input, compact=False, registry=reg,
    )
    return result
