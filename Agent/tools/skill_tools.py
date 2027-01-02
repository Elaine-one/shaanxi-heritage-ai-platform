# -*- coding: utf-8 -*-
"""``load_skill``：模型按名读取技能文档（Level 2/3 渐进加载的唯一入口）。

技能是**指令文本**，不是工具的实现——本工具只把技能文档读给模型，自身不执行
任何业务动作、不改任何状态。模型据此处返回的正文，去**组合调用**既有工具完成
该类工作（规划、修订、知识回答、攻略制作）。

单一职责：读一份文档。加参数、塞流程、把某个技能的逻辑写进本工具，都是把它
变成"超级工具"的开始，不做。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.core.contracts import HarnessRuntimeError
from Agent.runtime.tooling.tool_discovery_index import TOOL_DISCOVERY_TERMS
from Agent.runtime.tooling.tools import AsyncTool

#: 检索词元分隔：空白与常见中英文标点。逐词匹配，不要求整串出现。
_QUERY_SEPARATOR = re.compile(r"[\s,，、;；:：/\\|()（）\[\]【】]+")
#: 连续中文与 ASCII 词片段（中文自然语句通常无空格，整句做子串必然零命中）。
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_WORD = re.compile(r"[a-z0-9_]+")
_MAX_QUERY_TERMS = 64
_MAX_CJK_BIGRAMS = 48
#: 整串命中优先于单词命中（例：直接搜工具名）。
_EXACT_QUERY_BONUS = 100
#: 一次最多返回多少个 schema：够用即可，避免把目录整体灌回上下文。
_MAX_TOOL_MATCHES = 8
#: 零命中时给目录下限的名字上限（带 truncated/total 标记，不静默）。
_MAX_AVAILABLE_NAMES = 40

__all__ = [
    "LOAD_SKILL_TOOL",
    "SEARCH_TOOLS_TOOL",
    "build_load_skill_descriptor",
    "build_load_skill_tool",
    "build_search_tools_tool",
    "build_search_tools_descriptor",
]

LOAD_SKILL_TOOL = "load_skill"
SEARCH_TOOLS_TOOL = "search_tools"


def build_load_skill_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=LOAD_SKILL_TOOL,
        description=(
            "读取一个技能的说明文档，并照它执行这类工作。技能目录见系统提示，"
            "每条列出技能名与用途；按用户当前要做的活选择对应的技能。"
            "不带 resource 时返回该技能的正文；带 resource 时返回该技能下登记的"
            "资源文件（例如报告撰写规格）。本工具只读文档，不执行操作、不改变状态。"
        ),
        input_schema={"type": "object", "properties": {
            "name": {"type": "string", "minLength": 1,
                     "description": "技能名（见系统提示中的技能目录）"},
            "resource": {"type": "string", "minLength": 1,
                         "description": "可选：该技能下要读的资源相对路径"},
            "include_tools": {"type": "array", "items": {"type": "string", "minLength": 1},
                              "maxItems": 32, "uniqueItems": True,
                              "description": "读正文时也加载这些技能工具。缺少的工具可用 search_tools 按名查找。"},
        }, "required": ["name"], "additionalProperties": False},
        timeout_seconds=10, idempotent=True,
        recovery_safe=True,  # 只读技能文档，崩溃后未知回执可安全重读
        # 本地只读文档（非对外检索）：任务收尾预留期仍可加载——报告任务的
        # 阶段工具面包含本工具，收尾提示也要求"按本轮技能完成"；漏标会把
        # 收尾期的技能加载误拒为"新的检索已暂停"。
        finalization=True,
    )


def build_load_skill_tool(loader: Any) -> AsyncTool:
    """由组合根注入技能加载器；``loader`` 缺席即能力未装配（fail-closed）。"""

    async def load(*, name: str, resource: str | None = None, include_tools=None,
                   execution_context=None) -> dict:
        if loader is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="技能能力未装配",
                details={"capability": "skill"},
            )
        skill = loader.load(name)
        if skill is None:
            # 报出可用技能名：模型据此自我纠正，而不是反复猜同一个名字。
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message=f"没有这个技能：{name}",
                details={"available": [m.name for m in loader.catalogue()]},
            )
        if resource:
            content = loader.read_resource(name, resource)
            if content is None:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=f"技能 {name} 没有这份资源：{resource}",
                    details={"available": list(skill.resources)},
                )
            return {"name": name, "resource": resource, "content": content}
        permitted = (execution_context or {}).get("_allowed_tool_names")
        eligible = [t for t in skill.metadata.allowed_tools if permitted is None or t in permitted]
        initial = getattr(skill.metadata, "initial_tools", None)
        # 只改变本次新披露的定义。无搜索入口时，显式委托仍能取到全部获准工具。
        if initial is not None and permitted is not None and SEARCH_TOOLS_TOOL in permitted:
            requested = set(initial).union(include_tools or ())
            ready = [t for t in eligible if t in requested]
        else:
            ready = eligible
        deferred = [t for t in eligible if t not in ready]
        return {
            "name": name, "version": skill.metadata.version,
            "body": skill.body, "resources": list(skill.resources),
            "tools": ready,
            **({"discoverable": deferred} if deferred else {}),
        }

    return AsyncTool(build_load_skill_descriptor(), load)


def build_search_tools_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=SEARCH_TOOLS_TOOL,
        description=(
            "按关键词搜索可发现的延迟披露工具，并返回匹配工具的完整参数说明"
            "（名称、用途、入参 schema）。常驻工具的参数说明已在每步工具列表里，"
            "无需搜索；当不确定某个延迟工具是否存在、或需要查看其参数时使用。"
            "本工具只读，不执行任何操作。"
        ),
        input_schema={"type": "object", "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 200,
                      "description": "搜索关键词（工具名或用途描述）"},
        }, "required": ["query"], "additionalProperties": False},
        timeout_seconds=10, idempotent=True,
        recovery_safe=True,  # 只读目录搜索，崩溃后未知回执可安全重试
        # 本地目录索引（非对外检索）：收尾预留期仍可查工具参数，与 load_skill
        # 同一判定（按副作用语义，不按"检索"字面）。
        finalization=True,
    )


def _query_terms(query: str) -> tuple[str, ...]:
    """把模型给的检索词拆成可匹配的词元。

    模型常按用途搜索 "地图 地点 搜索 周边 交通 路线 天气"；要求整串出现
    会必然零命中，延迟加载的工具因此事实上不可发现。中文自然语句没有
    空白（"附近住哪里方便"），这里额外产出连续中文的二字词元与 ASCII
    单词片段——纯通用词法切分，不建同义词表、不做意图路由。
    """
    text = str(query or "").lower()
    terms = [part for part in _QUERY_SEPARATOR.split(text) if len(part) >= 2]
    terms.extend(match.group(0) for match in _ASCII_WORD.finditer(text)
                 if len(match.group(0)) >= 2)
    bigrams: list[str] = []
    for run in _CJK_RUN.findall(text):
        if len(run) < 2:
            continue
        bigrams.extend(run[index:index + 2] for index in range(len(run) - 1))
    if len(bigrams) > _MAX_CJK_BIGRAMS:
        # 长中文句：等距采样覆盖整句，不能只取前缀丢掉句尾的“附近/酒店/停车”。
        step = len(bigrams) / _MAX_CJK_BIGRAMS
        bigrams = [bigrams[int(index * step)] for index in range(_MAX_CJK_BIGRAMS)]
    terms.extend(bigrams)
    return tuple(dict.fromkeys(term for term in terms if len(term) >= 2))[:_MAX_QUERY_TERMS]


def _schema_terms(descriptor: ToolDescriptor) -> str:
    """参数面也可被搜索：属性名、说明、枚举值与必填名（如 citylimit、transport_mode）。"""
    schema = descriptor.input_schema if isinstance(descriptor.input_schema, Mapping) else {}
    parts: list[str] = []
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        for key, value in properties.items():
            parts.append(str(key))
            if isinstance(value, Mapping):
                for field in ("description", "title"):
                    text = value.get(field)
                    if isinstance(text, str) and text:
                        parts.append(text)
                enum = value.get("enum")
                if isinstance(enum, (list, tuple)):
                    parts.extend(str(item) for item in enum)
    required = schema.get("required")
    if isinstance(required, (list, tuple)):
        parts.extend(str(item) for item in required)
    return " ".join(parts).lower()


def _tool_score(*, exact: str, terms: tuple[str, ...],
                descriptor: ToolDescriptor) -> int:
    """名称 > 领域发现元数据 > 描述/参数面；词元命中越多越靠前。"""
    name = descriptor.name.lower()
    description = f"{descriptor.description or ''} {_schema_terms(descriptor)}".lower()
    meta_terms = TOOL_DISCOVERY_TERMS.get(descriptor.name, ())
    meta = " ".join(meta_terms).lower()
    score = 0
    for term in terms:
        if term in name:
            score += 3
        if meta and term in meta:
            score += 3
        if term in description:
            score += 1
    if exact:
        # 长句里领域短语可能落在抽样词元之外：直接按完整查询匹配元数据短语。
        score += 3 * sum(1 for phrase in meta_terms
                         if phrase and phrase.lower() in exact)
    if exact and (exact in name or exact in description or (meta and exact in meta)):
        score += _EXACT_QUERY_BONUS
    return score


def build_search_tools_tool(catalog: Any) -> AsyncTool:
    """由组合根注入工具目录；``catalog`` 缺席即能力未装配（fail-closed）。"""

    async def search(*, query: str, execution_context=None) -> dict:
        if catalog is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="工具目录未装配",
                details={"capability": "tool_catalog"},
            )
        terms = _query_terms(query)
        exact = query.strip().lower()
        scored: list[tuple[int, str, Any]] = []
        permitted = (execution_context or {}).get("_allowed_tool_names")
        entries = list(catalog.list_tools())
        # 混合目录（延迟加载）里常驻工具的完整 schema 已在工具列表里：
        # search_tools 只搜索隐藏的延迟工具，避免把同一 schema 再塞进
        # 工具结果并晋升重复项（普通目录仍可搜全部，兼容直接构造的测试）。
        deferred_only = any(isinstance(entry, str) for entry in entries)
        for entry in entries:
            if isinstance(entry, str):
                name = entry
                descriptor = catalog.get(name)
            else:
                if deferred_only:
                    continue
                descriptor = entry
                name = descriptor.name
            if descriptor is None:
                continue
            if not descriptor.available or (permitted is not None and name not in permitted):
                continue
            score = _tool_score(exact=exact, terms=terms, descriptor=descriptor)
            if score:
                scored.append((score, name, descriptor))
        # 名称/领域元数据/描述命中越多越靠前；同分按名称稳定排序，结果有界。
        scored.sort(key=lambda item: (-item[0], item[1]))
        # 精确点名优先。宽泛描述里的偶然命中不应让无关工具的整套
        # 参数在后续每次请求中常驻。没有点名时仍按能力和参数检索。
        named = [row for row in scored if row[1].lower() in terms]
        if named:
            scored = named
        matches = [{
            "name": descriptor.name,
            "description": descriptor.description,
            "input_schema": dict(descriptor.input_schema),
        } for _, _, descriptor in scored[:_MAX_TOOL_MATCHES]]
        if matches:
            return {"query": query, "matches": matches}
        # 零命中不等于没有能力：返回有界的工具名清单作为目录下限（只给
        # 名字、不给未请求的 schema），并明确提示可操作的重试方式。
        available: list[str] = []
        for entry in entries:
            name = entry if isinstance(entry, str) else entry.name
            descriptor = catalog.get(name) if isinstance(entry, str) else entry
            if descriptor is not None and not descriptor.available:
                continue
            if permitted is not None and name not in permitted:
                continue
            available.append(name)
        shown = available[:_MAX_AVAILABLE_NAMES]
        return {"query": query, "matches": [],
                "available_tools": shown,
                "available_total": len(available),
                "available_truncated": len(available) > len(shown),
                "note": ("没有按关键词匹配到工具；以上是当前可发现的工具名"
                         "（未列全时先用 2-4 字短关键词重试，如「附近」「步行」"
                         "「天气」「路线」，或用工具名精确搜索取得参数说明），"
                         "也可先 load_skill 查看相应技能。")}

    return AsyncTool(build_search_tools_descriptor(), search)
