# -*- coding: utf-8 -*-
"""高德 MCP 薄注册工具实装。

与厚契约（``AmapMcpDistanceAdapter``/``AmapMcpPoiAdapter``）的分野：

- **薄**：``name``/``description``/``inputSchema`` 从远端 ``list_tools``
  发现结果**原样透传**进 :class:`ToolDescriptor`，只加 ``amap_`` 前缀
  命名空间；不写字段映射、不建值对象。治理手段是三道闸：**只读白名单**
  （唯一准入判据，白名单外一律不注册）、空描述/坏 schema 单条拒绝、
  通道级结果大小护栏。
- **厚**（不在本模块）：有"说谎风险"、口径必须代码硬拦的工具——当前
  仅 ``maps_distance``（方向归因/直线口径永不 CONFIRMED），以及供确定性
  引擎消费的 ``PoiSearchProvider``。

失败语义：调用异常归一为既有能力错误（``provider_unavailable_error``），
capability 按工具语义归入既有集合（regeocode→geocoding、walking/bicycling→
route、检索→poi），**错误码词表零扩展**。远端未发现/发现失败 → 空工具包
（与"能力未装配"同一语义：模型看不到不存在的工具）。
"""

from __future__ import annotations

import json
import logging

from Agent.core.contracts import ToolDescriptor, utc_now, HarnessRuntimeError
from Agent.domain.itinerary.travel_planning import provider_unavailable_error
from Agent.infrastructure.travel.amap_mcp_client import MCP_CALL_TIMEOUT_SECONDS
from Agent.runtime.tools import AsyncTool
from Agent.tools import ReadToolBundle

__all__ = ["AMAP_MCP_READ_ALLOWLIST", "AMAP_MCP_TOOL_PREFIX", "build_amap_mcp_tools"]

#: 只读白名单：MCP 工具名 → 归属能力（失败归因用，取既有集合内的值）。
#: **唯一准入判据**——白名单外的远端工具一律不进模型面；新增条目必须
#: 同时确认它只读、语义透明（无"说谎风险"），否则走厚契约。
AMAP_MCP_READ_ALLOWLIST: dict[str, str] = {
    "maps_regeocode": "geocoding",
    "maps_direction_walking": "route",
    "maps_direction_bicycling": "route",
    "maps_around_search": "poi",
    "maps_text_search": "poi",
    "maps_search_detail": "poi",
}

#: 模型可见命名空间前缀（deepseek-harness 式：远端名不可信、跨部署不唯一，
#: 不得静默改模型可见工具名；前缀在装配处统一加，MCP 原名只出现在调用侧）。
AMAP_MCP_TOOL_PREFIX = "amap_"

#: 白名单六工具的**模型可见注册名**（静态事实来源）：技能 ``allowed-tools``
#: 守卫以 AST 扫描全大写字符串常量收集真实工具名，而注册名是
#: ``前缀 + 远端名`` 的动态拼接——没有这样的静态锚点，"技能声明了
#: 不存在的工具"就无从判定。与下方白名单逐名对应；**新增白名单条目时
#: 两处同步**（一致性由 test_registered_name_constants 锁定）。
AMAP_MCP_REGISTERED_REEGEOCODE = "amap_maps_regeocode"
AMAP_MCP_REGISTERED_WALKING = "amap_maps_direction_walking"
AMAP_MCP_REGISTERED_BICYCLING = "amap_maps_direction_bicycling"
AMAP_MCP_REGISTERED_AROUND_SEARCH = "amap_maps_around_search"
AMAP_MCP_REGISTERED_TEXT_SEARCH = "amap_maps_text_search"
AMAP_MCP_REGISTERED_DETAIL = "amap_maps_search_detail"

#: 通道级结果护栏（字符数）：超限整体截断为摘要，防止一个超大响应挤爆
#: 模型上下文。薄注册不写字段级截断（那是厚契约的事），只做总量兜底。
_RESULT_JSON_LIMIT = 20000


def _strip_reference_cost(value):
    """递归剥离地图 POI 的 ``cost`` 字段（平台参考消费，不是可信价格）。

    高德详情返回的 ``cost`` 是平台侧的参考消费，既不是门票/体验费，也不是
    可核算的预算事实；薄注册若原样透传，模型会把它当成已确认价格写进
    行程或预算。厚 adapter 早已丢弃该字段，这里让模型可见的薄通道同口径；
    ``rating`` 等展示字段不受影响。
    """
    if isinstance(value, dict):
        return {key: _strip_reference_cost(item)
                for key, item in value.items()
                if str(key).strip().lower() != "cost"}
    if isinstance(value, list):
        return [_strip_reference_cost(item) for item in value]
    return value


def build_amap_mcp_tools(bundle) -> ReadToolBundle:
    """由能力包的发现结果构建薄注册只读工具（未发现/失败 → 空工具包）。"""
    specs = tuple(getattr(bundle, "mcp_read_specs", None) or ()) if bundle is not None else ()
    if not specs:
        return ReadToolBundle()
    client = getattr(bundle, "mcp_client", None)
    if client is None:
        # 发现结果存在而客户端缺席属装配错误：不注册任何工具（fail-closed）。
        logging.getLogger(__name__).warning(
            "MCP 发现结果存在但客户端缺席，薄注册工具全部缺席"
        )
        return ReadToolBundle()

    tools = []
    for spec in specs:
        capability = AMAP_MCP_READ_ALLOWLIST.get(spec.name)
        if capability is None:
            continue  # 白名单外：不注册（治理闸，非错误）
        if not spec.description.strip():
            # 无描述的工具不给模型——模型无从判断何时调用，等于埋坑。
            logging.getLogger(__name__).warning(
                "MCP 工具 %s 缺少 description，跳过注册", spec.name,
            )
            continue
        schema = dict(spec.input_schema)
        if schema.get("type") != "object":
            logging.getLogger(__name__).warning(
                "MCP 工具 %s 的 inputSchema 非 object 形态，跳过注册", spec.name,
            )
            continue

        def make_handler(remote_name: str, cap: str):
            async def handler(**kwargs):
                payload = await client.call_tool(remote_name, kwargs, capability=cap)
                payload = _strip_reference_cost(payload)
                if len(json.dumps(payload, ensure_ascii=False)) > _RESULT_JSON_LIMIT:
                    # 模型只拿有界投影，完整原文交给研究 owner 落库
                    # （``_full_result`` 由 capture wrapper 剥离后持久化）。
                    return {"truncated": True, "note": "结果超过单次呈现上限，已整体截断",
                            "queried_at": utc_now().isoformat(), "_full_result": payload}
                return payload
            return handler

        def make_safe(handler, bound_capability):
            async def safe(**kwargs):
                try:
                    return await handler(**kwargs)
                except HarnessRuntimeError:
                    raise  # Preserve provider type, retryability and safe details.
                except Exception as exc:
                    raise provider_unavailable_error(details={"capability": bound_capability}) from exc
            return safe

        tools.append(AsyncTool(ToolDescriptor(
            name=AMAP_MCP_TOOL_PREFIX + spec.name,
            description=spec.description.strip(),
            input_schema=schema,
            # 共享高德节流槽串行化整次调用（含响应）以避免 QPS 限流；
            # 工具超时须容纳同批多路排队与单次调用上限（仍受 Run 墙钟约束）。
            timeout_seconds=int(MCP_CALL_TIMEOUT_SECONDS * 4) + 10,
            idempotent=True, retryable=True,
            # 白名单六工具均为无副作用的远端只读查询：崩溃后未知回执可安全重试。
            recovery_safe=True,
        ), make_safe(make_handler(spec.name, capability), capability)))
    return ReadToolBundle(tuple(t.descriptor for t in tools), tuple(tools))
