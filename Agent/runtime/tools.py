# -*- coding: utf-8 -*-
"""类型化异步工具生命周期（正式规格 §7.2 / D-05 / P-TOOL-01）。

基于 B01 ``ToolDescriptor`` 的最小调用协议：

- 校验 availability、timeout、retryable、input schema 边界；
- 结果严格以 ``tool_call_id`` 关联（D-05），允许乱序到达，**不引入
  ``pending_tool_calls`` 或内容匹配**；
- 并行仅在声明允许时执行（本批次所有工具均声明可并行）；
- 错误映射为统一 ``TOOL_ERROR`` / retryable 语义；
- **执行前授权边界（B04）**：工具调用前按 ``ToolDescriptor.permission_required``
  判定权限；无权限时不调用工具实现、不产生成功 TOOL_RESULT、不产生业务
  副作用，返回统一错误（复用既有 ErrorCode.THREAD_FORBIDDEN）。授权通过
  显式 ``PermissionProvider`` 注入，不使用 ContextVar/HTTP/auth/全局可变状态。

注意：完整 LangGraph tool adapter / 旧 ToolRegistry / LangChain wrapper 仅
盘点和迁移登记，不在 B03 改写（见 B03 实施记录）。
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Coroutine, Mapping, Protocol, runtime_checkable

from Agent.core.contracts import ErrorCode, ToolDescriptor, utc_now

from .errors import HarnessRuntimeError
from .model import ToolCallRequest

__all__ = [
    "AsyncTool",
    "ToolResult",
    "PermissionProvider",
    "InMemoryPermissionProvider",
    "ToolExecutor",
]


class PermissionProvider(Protocol):
    """工具执行前的权限判定协议（显式注入，禁止 ContextVar/全局可变状态）。"""

    def has_permission(self, actor_user_id: str | None, permission: str) -> bool:
        """``actor`` 是否拥有 ``permission``；None actor 视为未认证。"""
        ...  # pragma: no cover


class InMemoryPermissionProvider:
    """内存权限表（测试/本地验证用）：``actor -> set[permission]``。"""

    def __init__(self, permissions: dict[str, set[str]] | None = None) -> None:
        self._permissions = {k: set(v) for k, v in (permissions or {}).items()}

    def has_permission(self, actor_user_id: str | None, permission: str) -> bool:
        if actor_user_id is None:
            return False
        return permission in self._permissions.get(actor_user_id, set())


@dataclass(frozen=True)
class AsyncTool:
    """可执行工具：契约描述符 + 异步实现。"""

    descriptor: ToolDescriptor
    func: Callable[..., Awaitable[Any]]


#: 可由执行上下文注入的形参名（工具实现显式声明才注入）。
#: 二者同属「执行上下文事实」——由执行器从当前 Run 取值，模型 tool_call
#: 只带业务参数，因此伪造不了身份与线程归属。
_INJECTABLE_PARAMS = ("actor_user_id", "thread_id", "execution_context", "run_id", "is_cancelled")


def _declared_injectables(func: Callable[..., Any]) -> frozenset[str]:
    """工具实现显式声明了哪些可注入形参（执行上下文注入约定）。"""
    try:
        target = inspect.unwrap(func)
        params = inspect.signature(target).parameters
    except (TypeError, ValueError):  # 内置/不可内省实现：不注入
        return frozenset()
    return frozenset(name for name in _INJECTABLE_PARAMS if name in params)


@dataclass(frozen=True)
class ToolResult:
    """一次工具执行结果；``tool_call_id`` 是唯一关联键（D-05）。

    ``error_code`` 在授权/校验失败时携带统一 ``ErrorCode``（如无权限 →
    ``THREAD_FORBIDDEN``）；``retryable`` 表达是否可安全重试。
    """

    tool_call_id: str
    name: str
    ok: bool
    content: Any = None
    error_message: str | None = None
    error_code: ErrorCode | None = None
    retryable: bool = False
    duration_seconds: float = 0.0


class ToolExecutor:
    """按 ``tool_call_id`` 关联结果的最小工具执行器（内存测试实现）。

    输入/输出 schema 边界做**最小 required 字段检查**（不引入 jsonschema
    依赖）；完整 JSON Schema 校验与 MCP/旧工具适配属 B07。
    """

    def __init__(
        self,
        tools: list[AsyncTool],
        default_timeout_seconds: int,
        permission_provider: PermissionProvider | None = None,
    ) -> None:
        self._tools: dict[str, AsyncTool] = {t.descriptor.name: t for t in tools}
        self._default_timeout = default_timeout_seconds
        self._permission_provider = permission_provider
        # func 签名缓存（可注入形参集合）——构造期一次检测。
        self._injectables: dict[str, frozenset[str]] = {
            t.descriptor.name: _declared_injectables(t.func)
            for t in tools
        }

    def names(self) -> list[str]:
        return sorted(self._tools)

    def _injectable(self, tool: AsyncTool) -> frozenset[str]:
        return self._injectables.get(tool.descriptor.name, frozenset())

    def get_descriptor(self, name: str) -> ToolDescriptor | None:
        tool = self._tools.get(name)
        return tool.descriptor if tool else None

    def _validate_input(self, tool: AsyncTool, arguments: Mapping[str, Any]) -> None:
        """最小 schema 校验：required 字段必须存在（非 jsonschema 全量校验）。"""
        schema = tool.descriptor.input_schema or {}
        required = schema.get("required", [])
        for field_name in required:
            if field_name not in arguments:
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.VALIDATION_ERROR,
                    message=(
                        f"工具 {tool.descriptor.name} 缺少必需参数: {field_name}"
                    ),
                    details={"tool": tool.descriptor.name, "missing": field_name},
                )

    async def execute_one(
        self,
        call: ToolCallRequest,
        *,
        timeout_seconds: int | None = None,
        retry_limit: int = 0,
        retry_backoff_seconds: float = 1.0,
        actor_user_id: str | None = None,
        thread_id: str | None = None,
        execution_context: Mapping[str, Any] | None = None,
        run_id: str | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> ToolResult:
        """执行一次工具调用；timeout/retryable/关联键/授权全部在此集中。

        授权检查：若工具声明 ``permission_required``，执行前必须经
        ``PermissionProvider`` 判定通过；否则**不调用工具实现**、不产生成功
        TOOL_RESULT、不产生业务副作用，返回统一 ``THREAD_FORBIDDEN`` 错误。
        """
        tool = self._tools.get(call.name)
        if tool is None:
            return ToolResult(
                tool_call_id=call.tool_call_id, name=call.name, ok=False,
                error_message=f"工具不存在: {call.name}",
                retryable=False,
            )
        if not tool.descriptor.available:
            return ToolResult(
                tool_call_id=call.tool_call_id, name=call.name, ok=False,
                error_message=f"工具不可用: {call.name}",
                retryable=True,
            )
        permission = tool.descriptor.permission_required
        if permission is not None:
            allowed = (
                self._permission_provider is not None
                and self._permission_provider.has_permission(actor_user_id, permission)
            )
            if not allowed:
                return ToolResult(
                    tool_call_id=call.tool_call_id, name=call.name, ok=False,
                    error_message=f"无权调用工具: {call.name}（需要权限 {permission}）",
                    error_code=ErrorCode.THREAD_FORBIDDEN,
                    retryable=False,
                )
        try:
            self._validate_input(tool, call.arguments)
        except HarnessRuntimeError as exc:
            # 与权限拒绝等同类分支一致：校验失败也必须携带稳定错误码，
            # 否则调用方只能靠文案判断失败类别（真机诊断时曾因此丢失线索）。
            return ToolResult(
                tool_call_id=call.tool_call_id, name=call.name, ok=False,
                error_message=exc.error.message, error_code=exc.code,
                retryable=False,
            )

        limit = retry_limit if tool.descriptor.retryable else 0
        backoff = retry_backoff_seconds
        timeout = timeout_seconds or tool.descriptor.timeout_seconds or self._default_timeout

        kwargs = dict(call.arguments)
        injectable = self._injectable(tool)
        if "actor_user_id" in injectable:
            # 执行上下文注入（B07-C22 二期）：工具实现显式声明
            # ``actor_user_id`` 形参时，执行器把本次调用的 actor 传入——
            # 工具据此做 owner 边界校验；未声明的实现不受影响。
            kwargs["actor_user_id"] = actor_user_id
        if "thread_id" in injectable:
            # 同一机制的扩展（规划自发起）：``start_planning`` 需要当前
            # Thread 才能建草稿（一线程一份），而工具执行在后台 Run 里没有
            # HTTP request；线程归属由执行器注入，模型伪造不了。
            kwargs["thread_id"] = thread_id

        if "execution_context" in injectable:
            kwargs["execution_context"] = execution_context
        if "run_id" in injectable:
            kwargs["run_id"] = run_id
        if "is_cancelled" in injectable:
            kwargs["is_cancelled"] = is_cancelled

        last_error: Exception | None = None
        for attempt in range(limit + 1):
            if attempt > 0:
                await asyncio.sleep(backoff * attempt)
            started = utc_now()
            try:
                content = await asyncio.wait_for(tool.func(**kwargs), timeout=timeout)
                return ToolResult(
                    tool_call_id=call.tool_call_id, name=call.name, ok=True,
                    content=content,
                    duration_seconds=(utc_now() - started).total_seconds(),
                )
            except asyncio.TimeoutError:
                last_error = TimeoutError(f"工具超时({timeout}s): {call.name}")
            except HarnessRuntimeError as exc:
                # Preserve actionable domain failures (version conflict, invalid
                # reference, unavailable provider), not an opaque Python string.
                last_error = exc
                if not exc.retryable:
                    break
            except Exception as exc:  # noqa: BLE001 — 工具错误统一归一化为 TOOL_ERROR
                last_error = exc
        return ToolResult(
            tool_call_id=call.tool_call_id, name=call.name, ok=False,
            error_message=(last_error.error.message if isinstance(last_error, HarnessRuntimeError)
                           else f"{type(last_error).__name__}: {last_error}"),
            error_code=(last_error.code if isinstance(last_error, HarnessRuntimeError)
                        else ErrorCode.TOOL_ERROR),
            retryable=(last_error.retryable if isinstance(last_error, HarnessRuntimeError)
                       else tool.descriptor.retryable),
        )

    async def execute_parallel(
        self,
        calls: list[ToolCallRequest],
        *,
        timeout_seconds: int | None = None,
        retry_limit: int = 0,
        retry_backoff_seconds: float = 1.0,
        actor_user_id: str | None = None,
        thread_id: str | None = None,
        execution_context: Mapping[str, Any] | None = None,
        run_id: str | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> list[ToolResult]:
        """并行执行多个调用；结果按各自 ``tool_call_id`` 关联（乱序合法）。

        授权按调用独立判定：并行中一个无权限、一个有权限时，结果仍按
        ``tool_call_id`` 正确关联，不串线。
        """
        if not calls:
            return []
        results = await asyncio.gather(
            *[
                self.execute_one(
                    call, timeout_seconds=timeout_seconds,
                    retry_limit=retry_limit,
                    retry_backoff_seconds=retry_backoff_seconds,
                    actor_user_id=actor_user_id,
                    thread_id=thread_id,
                    execution_context=execution_context,
                    run_id=run_id,
                    is_cancelled=is_cancelled,
                )
                for call in calls
            ]
        )
        # 显式保证每个结果与其请求一一对应（不按返回顺序猜测归属）。
        by_id = {c.tool_call_id: r for c, r in zip(calls, results)}
        return [by_id[c.tool_call_id] for c in calls]
