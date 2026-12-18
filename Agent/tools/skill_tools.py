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
from collections.abc import Callable
from typing import Any

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.runtime import HarnessRuntimeError
from Agent.runtime.tools import AsyncTool

#: 检索词元分隔：空白与常见中英文标点。逐词匹配，不要求整串出现。
_QUERY_SEPARATOR = re.compile(r"[\s,，、;；:：/\\|()（）\[\]【】]+")
_MAX_QUERY_TERMS = 12
#: 整串命中优先于单词命中（例：直接搜工具名）。
_EXACT_QUERY_BONUS = 100
#: 一次最多返回多少个 schema：够用即可，避免把目录整体灌回上下文。
_MAX_TOOL_MATCHES = 8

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
        }, "required": ["name"], "additionalProperties": False},
        timeout_seconds=10, idempotent=True,
    )


def build_load_skill_tool(loader: Any) -> AsyncTool:
    """由组合根注入技能加载器；``loader`` 缺席即能力未装配（fail-closed）。"""

    async def load(*, name: str, resource: str | None = None) -> dict:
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
        return {
            "name": name, "version": skill.metadata.version,
            "body": skill.body, "resources": list(skill.resources),
            "tools": list(skill.metadata.allowed_tools),
        }

    return AsyncTool(build_load_skill_descriptor(), load)


def build_search_tools_descriptor() -> ToolDescriptor:
    return ToolDescriptor(
        name=SEARCH_TOOLS_TOOL,
        description=(
            "按关键词搜索可用工具，并返回匹配工具的完整参数说明（名称、用途、"
            "入参 schema）。当不确定某个工具是否存在、或需要查看某工具的参数时"
            "使用。本工具只读，不执行任何操作。"
        ),
        input_schema={"type": "object", "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 200,
                      "description": "搜索关键词（工具名或用途描述）"},
        }, "required": ["query"], "additionalProperties": False},
        timeout_seconds=10, idempotent=True,
    )


def _query_terms(query: str) -> tuple[str, ...]:
    """把模型给的检索词拆成可匹配的词元。

    模型常按用途搜索 "地图 地点 搜索 周边 交通 路线 天气"；要求整串出现
    会必然零命中，延迟加载的工具因此事实上不可发现。
    """
    terms = [part for part in _QUERY_SEPARATOR.split(query.lower()) if len(part) >= 2]
    return tuple(dict.fromkeys(terms))[:_MAX_QUERY_TERMS]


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
            haystack = f"{name} {descriptor.description}".lower()
            score = sum(1 for term in terms if term in haystack)
            if exact and exact in haystack:
                score += _EXACT_QUERY_BONUS
            if score:
                scored.append((score, name, descriptor))
        # 名称/描述命中词元越多越靠前；同分按名称稳定排序，结果有界。
        scored.sort(key=lambda item: (-item[0], item[1]))
        matches = [{
            "name": descriptor.name,
            "description": descriptor.description,
            "input_schema": dict(descriptor.input_schema),
        } for _, _, descriptor in scored[:_MAX_TOOL_MATCHES]]
        if matches:
            return {"query": query, "matches": matches}
        # 零命中不等于没有能力：返回有界的工具名清单作为目录下限，模型可
        # 用精确名称再搜（取得完整 schema）或加载对应技能。只给名字，
        # 不把未请求的 schema 灌进上下文。
        available = [name for name in (
            entry if isinstance(entry, str) else entry.name for entry in entries)
            if permitted is None or name in permitted]
        return {"query": query, "matches": [],
                "available_tools": available[:_MAX_TOOL_MATCHES * 5],
                "note": ("没有按关键词匹配到工具；以上是当前可发现的工具名，"
                         "可用工具名精确搜索以取得参数说明，或先 load_skill 查看相应技能。")}

    return AsyncTool(build_search_tools_descriptor(), search)
