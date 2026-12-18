# -*- coding: utf-8 -*-
"""高德 MCP 会话客户端。

定位：**只负责把一次 MCP 工具调用变成解析后的 JSON 对象**——传输与会话
生命周期、超时、取消穿透、错误归一。厂商字段解析与领域值对象映射属
``amap_mcp_adapter``；本模块**不 import 任何领域契约**，也不 import
``Agent.domain.*``。

为什么用官方 ``mcp`` SDK 而不是 ``langchain-mcp-adapters``：后者的产品
形态是把 MCP 工具**直接交给模型**（``load_mcp_tools`` 产出 LangChain
工具），而本项目的架构决定正好相反——MCP 藏在领域契约后面，模型只看到
我们自己的工具。用它的 adapter 等于把已被否决的设计换个名字引回来。

会话生命周期：``streamablehttp_client``/``sse_client`` 与 ``ClientSession``
都是异步上下文管理器，专属 owner 任务用 ``AsyncExitStack`` 同任务进出，
请求只等待握手与调用工具；关闭通知 owner 并等待。``open``/``aclose`` 幂等。
取消请求不取消共享会话，关闭等待者取消仍穿透。**建会话失败即 fail-closed**：
抛统一能力错误，不重试、**不降级到 REST**——静默换实现会让"这次走的是哪条
链路、报的是哪个口径的数"变得不可审计。

返回形态（实测，亦经旧栈日志双向印证）：所有工具都是**单个 ``text``
content 块 + 裸 JSON 正文**，**没有 ``structuredContent``**。
该形态在此固定，上层不必各写一遍提取逻辑。

安全：带 key 的完整 URL 只存在于 ``self._endpoint`` + ``self._api_key``，
**不进入日志、异常或错误详情**；日志只记工具名与异常**类型名**。
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any, Mapping

from Agent.core.contracts import ErrorCode
from Agent.domain.itinerary.travel_planning import (
    provider_unavailable_error,
    validate_unavailable_capability,
)
from Agent.infrastructure.travel.amap_rate_limit import amap_request_slot
from Agent.runtime import HarnessRuntimeError

__all__ = [
    "AmapMcpClient",
    "DEFAULT_MCP_ENDPOINT",
    "MCP_TRANSPORTS",
    "MCP_HANDSHAKE_TIMEOUT_SECONDS",
    "MCP_CALL_TIMEOUT_SECONDS",
    "McpToolSpec",
]


@dataclass(frozen=True)
class McpToolSpec:
    """远端工具面的一个条目（薄注册的原始素材）。

    字段**原样透传**，不做领域映射：``input_schema`` 是厂商 JSON Schema
    dict，是否可进模型面由调用方（白名单 + 工具实装层）裁决；本类型只
    保证"name 非空且 schema 是 dict"两个最低形态事实。
    """

    name: str
    description: str
    input_schema: Mapping[str, Any]

_LOG = logging.getLogger(__name__)

#: 高德 MCP Streamable HTTP 端点。历史上实测 ``/mcp`` 是 ``/sse`` 的**超集**
#: （``maps_around_search`` 多一个 ``strategy`` 参数），故默认取 ``/mcp``。
#: 高德已于 2026-03-17 下线通用级 SSE MCP 服务（官方 changelog）。
DEFAULT_MCP_ENDPOINT = "https://mcp.amap.com/mcp"

#: 可用传输。``sse`` 仅为对接其他自建 MCP 服务的兼容选项保留；高德公网
#: 端点只支持 ``streamable_http``（SSE 已于 2026-03-17 下线）。
MCP_TRANSPORTS: frozenset[str] = frozenset({"streamable_http", "sse"})

#: 握手超时（秒）。实测握手约 2 秒，给足余量。
MCP_HANDSHAKE_TIMEOUT_SECONDS = 15.0

#: 单次工具调用超时（秒）。**按最坏情况定**：地图接口在冷启动/跨城查询
#: 时明显偏慢，按均值定会让长尾查询被误判成失败。
MCP_CALL_TIMEOUT_SECONDS = 25.0

_MCP_SHUTDOWN_TIMEOUT_SECONDS = 5.0
_MCP_CANCEL_JOIN_TIMEOUT_SECONDS = 1.0
_MCP_HANDSHAKE_WAIT_GRACE_SECONDS = 5.0


def _classify_upstream_error(text: str) -> str:
    """把高德业务错误文本归入受控原因；不保存/回传上游正文。"""
    upper = str(text or "").upper()
    if any(token in upper for token in
           ("CUQPS", "QPS", "RATE_LIMIT", "RATE LIMIT", "TOO MANY")):
        return "rate_limited"
    if any(token in upper for token in
           ("10003", "DAILY", "QUOTA", "OVER_LIMIT")):
        return "quota_exhausted"
    if any(token in upper for token in ("TIMEOUT", "TIMED OUT")):
        return "timeout"
    return "upstream_error"


def _mcp_sdk():
    """惰性取 mcp SDK（import 本模块时零依赖加载、零网络）。

    单独抽成函数是为了给测试一个明确的替换点：会话与传输都由 SDK 构造，
    不抽出这一层就只能靠打桩第三方内部结构来测。
    """
    from mcp import ClientSession
    from mcp.client.sse import sse_client
    from mcp.client.streamable_http import streamablehttp_client

    return ClientSession, sse_client, streamablehttp_client


class AmapMcpClient:
    """高德 MCP 会话客户端（会话 owner 显式；``aclose`` 幂等且不抛）。

    用法::

        client = AmapMcpClient(api_key=key)
        try:
            payload = await client.call_tool(
                "maps_distance", {...}, capability="distance",
            )
        finally:
            await client.aclose()

    ``capability`` 逐次传入而非构造期固定：同一条会话会被测距、POI、天气
    三类能力共用，失败归属必须由调用点决定，否则错误详情会把 POI 的失败
    报成天气的。
    """

    def __init__(
        self, *, api_key: str, endpoint: str = DEFAULT_MCP_ENDPOINT,
        transport: str = "streamable_http",
        handshake_timeout: float = MCP_HANDSHAKE_TIMEOUT_SECONDS,
        call_timeout: float = MCP_CALL_TIMEOUT_SECONDS,
    ) -> None:
        if not isinstance(api_key, str) or not api_key.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="地图服务凭据缺失",
            )
        if not isinstance(endpoint, str) or not endpoint.startswith("https://"):
            # 明文 http 会把凭据暴露在链路上——这一条不是风格问题。
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="地图服务端点必须为 https",
            )
        if transport not in MCP_TRANSPORTS:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="地图服务传输方式不合法",
            )
        self._api_key = api_key
        self._endpoint = endpoint
        self._transport = transport
        self._handshake_timeout = handshake_timeout
        self._call_timeout = call_timeout
        self._stack: AsyncExitStack | None = None
        self._session: Any | None = None
        self._closed = False
        self._owner: asyncio.Task | None = None
        self._ready: asyncio.Future | None = None
        self._stop: asyncio.Event | None = None
        self._slot_lock: asyncio.Lock | None = None

    def _get_slot_lock(self) -> asyncio.Lock:
        """串行化 owner 槽位的状态切换（open/aclose/invalidate）。"""
        if self._slot_lock is None:
            self._slot_lock = asyncio.Lock()
        return self._slot_lock

    @staticmethod
    def _closed_error() -> HarnessRuntimeError:
        return HarnessRuntimeError.from_error(
            code=ErrorCode.VALIDATION_ERROR, message="地图服务会话已关闭",
        )

    @property
    def is_open(self) -> bool:
        """会话是否已建立（供装配期诊断与测试断言）。"""
        return self._session is not None

    @property
    def provider_name(self) -> str:
        """provenance 标识（审计与测试断言用；不含端点与凭据）。"""
        return f"amap_mcp_{self._transport}"

    def _transport_cm(self):
        """按传输方式取上下文管理器（**带 key 的 URL 在此生成，不外传**）。"""
        _, sse_client, streamablehttp_client = _mcp_sdk()
        url = f"{self._endpoint}?key={self._api_key}"
        if self._transport == "sse":
            return sse_client(url, timeout=self._handshake_timeout)
        return streamablehttp_client(url, timeout=self._handshake_timeout)

    async def _wait_owner_exit(self, owner: asyncio.Task) -> None:
        """有界等待会话 owner 退出；不抛业务异常，外取消仍穿透。"""
        if owner.done():
            return
        try:
            await asyncio.wait({owner}, timeout=_MCP_SHUTDOWN_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            raise
        if not owner.done():
            _LOG.warning("地图服务会话 owner 关闭超时，发送取消")
            owner.cancel()
            try:
                await asyncio.wait({owner}, timeout=_MCP_CANCEL_JOIN_TIMEOUT_SECONDS)
            except asyncio.CancelledError:
                raise
        if owner.done() and not owner.cancelled():
            try:
                owner.exception()
            except BaseException:  # noqa: BLE001 - 取回异常，避免未检索告警
                pass

    async def _invalidate_session(self, *, session, owner) -> None:
        """作废失效会话（不置 ``_closed``），下一次 open 重新握手。

        ``session``/``owner`` 是调用时使用的实例：若期间已切换到新会话，
        只结束旧 owner，不清掉新会话的状态。
        """
        async with self._get_slot_lock():
            if self._session is session and self._owner is owner:
                self._session = None
                if self._stop is not None:
                    self._stop.set()
        if owner is not None:
            await self._wait_owner_exit(owner)

    async def _await_handshake(
        self, ready: asyncio.Future, owner: asyncio.Task | None,
        capability: str,
    ) -> bool:
        """等待共享握手完成；超时有界收口，避免 owner 异常早退时永久挂起。"""
        if ready is None:
            raise provider_unavailable_error(details={"capability": capability})
        try:
            return await asyncio.wait_for(
                asyncio.shield(ready),
                timeout=self._handshake_timeout + _MCP_HANDSHAKE_WAIT_GRACE_SECONDS,
            )
        except asyncio.CancelledError:
            # owner 被取消时 ready 也会被取消；这对等待者是能力失败，不是
            # 调用方取消。仅在当前任务本身未被取消时转换。
            current = asyncio.current_task()
            if ready.cancelled() and (current is None or current.cancelling() == 0):
                raise provider_unavailable_error(
                    details={"capability": capability}, reason="transport_error",
                ) from None
            raise
        except asyncio.TimeoutError:
            _LOG.warning("地图服务会话握手等待超时")
            if owner is not None and not owner.done():
                owner.cancel()
            raise provider_unavailable_error(
                details={"capability": capability}, reason="timeout",
            ) from None

    async def open(self, *, capability: str) -> None:
        """建立会话并完成 MCP 握手（幂等）。

        失败（网络/超时/握手拒绝）归为 ``capability`` 的能力失败：**不重试、
        不降级**。``capability`` 必填，因为"建不起会话"这件事本身不带能力
        归属，只能由调用方声明。

        ``capability`` 在入口处**提前**校验：它的合法性只在失败路径上才会
        被 ``provider_unavailable_error`` 检查，不提前校验就会把"上游不可用"
        延迟误报成"参数不合法"。
        """
        validate_unavailable_capability(capability)
        if self._closed:
            raise self._closed_error()
        while True:
            wait_ready: asyncio.Future | None = None
            wait_owner: asyncio.Task | None = None
            async with self._get_slot_lock():
                if self._closed:
                    raise self._closed_error()
                if self._session is not None:
                    return
                owner = self._owner
                if owner is not None and not owner.done():
                    ready = self._ready
                    if ready is not None and not ready.done():
                        # 并发请求共享同一次握手；不重复创建 owner。
                        wait_ready, wait_owner = ready, owner
                else:
                    ready = asyncio.get_running_loop().create_future()
                    stop = asyncio.Event()
                    self._ready, self._stop = ready, stop
                    owner = asyncio.create_task(
                        self._own_session(ready, stop), name="amap-mcp-owner")
                    self._owner = owner
                    wait_ready, wait_owner = ready, owner
            if wait_ready is not None:
                ok = await self._await_handshake(wait_ready, wait_owner, capability)
                if self._closed:
                    raise self._closed_error()
                if ok:
                    return
                raise provider_unavailable_error(details={"capability": capability})
            # 旧 owner 正在收尾（握手失败或会话已作废）：等它退出后重试槽位。
            await self._wait_owner_exit(owner)
            if self._closed:
                raise self._closed_error()
            if not owner.done():
                raise provider_unavailable_error(
                    details={"capability": capability}, reason="timeout",
                )

    async def _own_session(self, ready: asyncio.Future, stop: asyncio.Event) -> None:
        """同一宿主任务进入和退出 SDK 的 AnyIO task group/cancel scope。"""
        stack = AsyncExitStack()
        try:
            ClientSession, _, _ = _mcp_sdk()
            opened = await stack.enter_async_context(self._transport_cm())
            # streamable_http 产出 (read, write, get_session_id) 三元组，
            # sse 产出 (read, write) 二元组——只取前两个。
            session = await stack.enter_async_context(
                ClientSession(opened[0], opened[1]),
            )
            await session.initialize()
            self._stack, self._session = stack, session
            if not ready.done():
                ready.set_result(True)
            await stop.wait()
        except asyncio.CancelledError:
            if not ready.done():
                ready.cancel()
            raise
        except Exception as exc:
            _LOG.warning("地图服务会话建立失败：%s", type(exc).__name__)
            if not ready.done():
                ready.set_result(False)
        finally:
            self._session = None
            # 退出也必须在 owner 内完成，不能 create_task(stack.aclose())。
            try:
                await stack.aclose()
            except Exception as exc:
                _LOG.warning("地图服务会话清理异常：%s", type(exc).__name__)
            self._stack = None

    async def aclose(self) -> None:
        """关闭会话（幂等、不抛）。

        通知会话 owner 退出；并发关闭等待同一个任务，不重复退出生成器。
        调用方取消仍穿透，但不取消共享 owner 的正常收尾。
        """
        self._closed = True
        async with self._get_slot_lock():
            owner = self._owner
            stop = self._stop
        if stop is not None:
            stop.set()
        if owner is None:
            return
        # 握手中关闭也须有界；取消 owner 后由它在原任务中退出上下文。
        try:
            done, _ = await asyncio.wait(
                {owner}, timeout=_MCP_SHUTDOWN_TIMEOUT_SECONDS
            )
            if done:
                if not owner.cancelled():
                    owner.result()
                return
            _LOG.warning("地图服务会话 owner 关闭超时，发送取消")
            owner.cancel()
            done, _ = await asyncio.wait(
                {owner}, timeout=_MCP_CANCEL_JOIN_TIMEOUT_SECONDS
            )
            if not done:
                _LOG.error("地图服务会话 owner 忽略取消，未能在期限内退出")
                return
            if not owner.cancelled():
                owner.result()
        except asyncio.CancelledError:
            if owner.done() and owner.cancelled():
                return
            raise
        except Exception as exc:
            _LOG.warning("地图服务会话清理异常：%s", type(exc).__name__)

    async def call_tool(
        self, name: str, arguments: Mapping[str, Any], *, capability: str,
    ) -> dict:
        """调用一个 MCP 工具，返回解析后的 JSON **对象**。

        会话未建立则惰性握手。**任何形态偏差都归一为能力失败**：``isError``、
        无 ``text`` 块、正文非 JSON、解析结果不是对象（数组/标量）。后者尤其
        重要——上层拿到的会是一个"看起来正常的空结构"，比直接失败难发现得多。

        超时按 ``call_timeout`` 收口；``CancelledError`` 原样穿透（不重试、
        不吞掉）。
        """
        if not isinstance(name, str) or not name.strip():
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR, message="地图工具名缺失",
            )
        await self.open(capability=capability)
        session = self._session
        owner = self._owner
        try:
            # 与 REST 共用同一高德 key 的节流槽：高德 QPS 很低，模型一批并发
            # 调用会瞬时触发 CUQPS_HAS_EXCEEDED_THE_LIMIT；串行化起点并保持
            # 最小间隔，不把限流伪装成“能力不可用”。
            async with amap_request_slot():
                result = await asyncio.wait_for(
                    session.call_tool(name, dict(arguments)),
                    timeout=self._call_timeout,
                )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            _LOG.warning("地图工具 %s 调用超时", name)
            await self._invalidate_session(session=session, owner=owner)
            raise provider_unavailable_error(
                details={"capability": capability}, reason="timeout",
            ) from None
        except Exception as exc:
            _LOG.warning("地图工具 %s 调用失败：%s", name, type(exc).__name__)
            await self._invalidate_session(session=session, owner=owner)
            raise provider_unavailable_error(
                details={"capability": capability}, reason="transport_error",
            ) from None
        return self._extract_object(name, result, capability)

    async def list_tools(self, *, capability: str = "poi") -> tuple[McpToolSpec, ...]:
        """发现远端工具面（薄注册：装配期握手 + ``list_tools``）。

        与 :meth:`call_tool` 同一套会话/超时/形态纪律：会话未建立则惰性
        握手；任何形态偏差归一为能力失败（不重试、不降级）。分页按协议
        取全（高德当前单页返回全部工具，但实现不依赖这一点）。条目
        **原样透传**——不过滤、不映射：白名单与命名空间是工具实装层的
        治理决策，不是传输层的。

        形态守卫（逐条跳过而非整体失败，保证一个坏条目不拖垮整个清单）：
        ``name`` 非字符串/为空、``inputSchema`` 非 dict 的条目不计入；
        ``description`` 非字符串按空串透传（空描述工具由上层拒绝注册）。
        """
        validate_unavailable_capability(capability)
        await self.open(capability=capability)
        session = self._session
        owner = self._owner
        specs: list[McpToolSpec] = []
        cursor: str | None = None
        while True:
            try:
                result = await asyncio.wait_for(
                    session.list_tools(cursor=cursor),
                    timeout=self._call_timeout,
                )
            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError:
                _LOG.warning("地图工具清单获取超时")
                await self._invalidate_session(session=session, owner=owner)
                raise provider_unavailable_error(
                    details={"capability": capability}, reason="timeout",
                ) from None
            except Exception as exc:
                _LOG.warning("地图工具清单获取失败：%s", type(exc).__name__)
                await self._invalidate_session(session=session, owner=owner)
                raise provider_unavailable_error(
                    details={"capability": capability}, reason="transport_error",
                ) from None
            for tool in getattr(result, "tools", None) or ():
                name = getattr(tool, "name", None)
                if not isinstance(name, str) or not name.strip():
                    continue
                schema = getattr(tool, "inputSchema", None)
                if not isinstance(schema, dict):
                    continue
                description = getattr(tool, "description", None)
                specs.append(McpToolSpec(
                    name=name,
                    description=description if isinstance(description, str) else "",
                    input_schema=schema,
                ))
            cursor = getattr(result, "nextCursor", None)
            if not cursor:
                break
        return tuple(specs)

    @staticmethod
    def _extract_object(name: str, result: Any, capability: str) -> dict:
        """从工具返回中取出 JSON 对象（形态不符一律 fail-closed）。"""
        if getattr(result, "isError", False):
            error_text = ""
            for block in getattr(result, "content", ()) or ():
                if getattr(block, "type", None) == "text":
                    candidate = getattr(block, "text", None)
                    if isinstance(candidate, str) and candidate.strip():
                        error_text = candidate.strip()
                        break
            reason = _classify_upstream_error(error_text)
            _LOG.warning("地图工具 %s 返回错误状态（reason=%s）", name, reason)
            raise provider_unavailable_error(
                details={"capability": capability}, reason=reason,
                retryable=(reason not in {"quota_exhausted"}),
            )
        text: str | None = None
        for block in getattr(result, "content", ()) or ():
            if getattr(block, "type", None) != "text":
                continue
            candidate = getattr(block, "text", None)
            if isinstance(candidate, str) and candidate.strip():
                text = candidate
                break
        if text is None:
            _LOG.warning("地图工具 %s 未返回文本内容", name)
            raise provider_unavailable_error(
                details={"capability": capability}, reason="invalid_response",
                retryable=False,
            )
        try:
            payload = json.loads(text)
        except ValueError:
            _LOG.warning("地图工具 %s 正文非 JSON", name)
            raise provider_unavailable_error(
                details={"capability": capability}, reason="invalid_response",
                retryable=False,
            )
        if not isinstance(payload, dict):
            _LOG.warning("地图工具 %s 正文非 JSON 对象", name)
            raise provider_unavailable_error(
                details={"capability": capability}, reason="invalid_response",
                retryable=False,
            )
        return payload
