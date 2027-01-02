"""Fixed graph query vocabulary shared by the tool and read adapter."""
from __future__ import annotations

import math

PROJECT_QUERIES = frozenset({
    "project_dynasties", "related", "inheritors", "lineage",
    "recognitions", "people", "organizations", "places",
})
REGION_SCOPES = ("any", "display", "distribution", "applicant", "related", "place")
REGION_OPTIONS = {"region_scope", "region_match"}
ENTRY_FILTERS = {"level", "batch", "year", "protection_unit", "has_protection_unit"}
PROJECT_FILTERS = {"heritage_id", "name", "category", "region", "person", "organization", "place"} | ENTRY_FILTERS

# An option outside the current mode is a validation error, even when its value
# would be valid on its own. In particular a region query cannot ignore an ID.
MODE_FIELDS = {
    "projects": PROJECT_FILTERS | REGION_OPTIONS,
    "nearby": {"heritage_id", "name", "max_distance_km"},
    "region": {"subject"} | REGION_OPTIONS,
    "related": {"heritage_id", "relation"},
    "recognitions": {"heritage_id", "applicant"} | ENTRY_FILTERS,
    "people": {"heritage_id", "person", "role"},
    "inheritors": {"heritage_id", "person", "level", "batch"},
    "organizations": {"heritage_id", "organization", "role"},
    "places": {"heritage_id", "place"},
    "dynasty": {"subject"},
    "timeline": set(),
    "project_dynasties": {"heritage_id"},
    "lineage": {"heritage_id"},
}
TEXT_LIMITS = {"subject": 100, "category": 32, "name": 32, "region": 100,
               "person": 64, "organization": 100, "place": 100, "role": 100,
               "applicant": 100, "protection_unit": 100, "level": 32}
ENUMS = {"region_scope": REGION_SCOPES, "region_match": ("all", "any"),
         "relation": ("category", "region", "level")}
NUMBERS = {"year": 9999, "batch": 9999, "offset": 100000, "limit": 20}


def validate_query(mode: str, raw: dict) -> dict:
    """The reader receives numeric project IDs. Validate before connecting."""
    if not isinstance(mode, str) or mode not in MODE_FIELDS:
        raise ValueError("图谱查询模式不支持")
    if raw.keys() - MODE_FIELDS[mode] - {"limit", "offset"}:
        raise ValueError("筛选字段与查询模式不匹配")
    args = dict(raw)
    for key, value in args.items():
        if key in TEXT_LIMITS:
            if not isinstance(value, str) or not value.strip() or len(value) > TEXT_LIMITS[key]:
                raise ValueError(f"{key} 需为非空文本且长度不超过 {TEXT_LIMITS[key]}")
            args[key] = value.strip()
        elif key in ENUMS and value not in ENUMS[key]:
            raise ValueError(f"{key} 取值不支持")
        elif key in NUMBERS:
            minimum = 0 if key == "offset" else 1
            if type(value) is not int or not minimum <= value <= NUMBERS[key]:
                raise ValueError(f"{key} 数值或类型不合法")
        elif key == "has_protection_unit" and type(value) is not bool:
            raise ValueError("has_protection_unit 必须为布尔值")
        elif key == "heritage_id" and (type(value) is not int or not 0 < value < 2**63):
            raise ValueError("非遗项目编号无效")
        elif key == "max_distance_km" and (
            type(value) not in (int, float) or not 0 < value < math.inf
        ):
            raise ValueError("max_distance_km 必须为有限正数")
    if mode in PROJECT_QUERIES and "heritage_id" not in args:
        raise ValueError("该查询需要 heritage_id")
    if mode in {"region", "dynasty"} and "subject" not in args:
        raise ValueError("该查询需要 subject")
    if mode == "related" and "relation" not in args:
        raise ValueError("关联查询需要 relation")
    if mode == "nearby" and not {"name", "heritage_id"} & args.keys():
        raise ValueError("邻近查询需要项目编号或名称")
    if mode == "projects" and not PROJECT_FILTERS & args.keys():
        raise ValueError("项目查询至少需要一个筛选条件")
    if args.get("has_protection_unit") is False and "protection_unit" in args:
        raise ValueError("不能同时查无保护单位记录和指定的保护单位")
    if "protection_unit" in args and "region" in args and args.get("region_scope", "any") == "any":
        raise ValueError("保护单位与地区联查须指定地区口径，按申报关系查询请选择 applicant")
    if REGION_OPTIONS & args.keys() and mode == "projects" and "region" not in args:
        raise ValueError("地区筛选选项需要 region")
    if mode == "region" or "region" in args:
        value = args.get("region", args.get("subject"))
        if any(not term.strip() for term in value.split("、")):
            raise ValueError("地区列表不能包含空项")
    return args
