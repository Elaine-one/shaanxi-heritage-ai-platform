# -*- coding: utf-8 -*-
"""类型化异步工具生命周期。

基于 ``ToolDescriptor`` 的调用协议：

- 校验 availability、timeout、retryable、input schema 边界；
- 结果严格以 ``tool_call_id`` 关联，允许乱序到达，不使用内容匹配；
- 执行前授权按 ``ToolDescriptor.permission_required`` 判定；无权限时不调用
  工具实现、不产生成功 TOOL_RESULT、不产生业务副作用，返回统一
  ``THREAD_FORBIDDEN``。授权经显式 ``PermissionProvider`` 注入，不使用
  ContextVar/HTTP/auth/全局可变状态；
- 错误映射为统一 ``TOOL_ERROR`` / retryable 语义；
- 并行批次由调用方（Harness/agent kernel）按 descriptor 的调度字段编排；
  本执行器负责同批调用的独立关联、独立授权与结果顺序。
"""

from __future__ import annotations

import asyncio
import inspect
import time
import json
from itertools import islice
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Protocol, Sequence
from jsonschema import FormatChecker, validators

from Agent.core.contracts import ErrorCode, ToolDescriptor
from Agent.core.contracts.immutable import unfreeze_json

from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.runtime.models.model import ToolCallRequest
from Agent.runtime.execution.retry import retry_delay_seconds  # noqa: F401 — 单一退避实现，本模块再导出

__all__ = [
    "AsyncTool",
    "ToolResult",
    "PermissionProvider",
    "InMemoryPermissionProvider",
    "ToolExecutor",
    "ProvenToolOutcome",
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
class ProvenToolOutcome:
    """Explicit owner assertion of a committed result; None is no proof."""
    content: Any


@dataclass(frozen=True)
class AsyncTool:
    """可执行工具：契约描述符 + 异步实现。"""

    descriptor: ToolDescriptor
    func: Callable[..., Awaitable[Any]]
    # Optional owner query, never a second mutation implementation or model tool.
    reconcile: Callable[..., Awaitable[ProvenToolOutcome | None]] | None = None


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
    """一次工具执行结果；``tool_call_id`` 是唯一关联键。

    ``error_code`` 在授权/校验失败时携带统一 ``ErrorCode``（如无权限 →
    ``THREAD_FORBIDDEN``）；``retryable`` 表达是否可安全重试；
    ``details`` 只承接领域错误已有的安全结构化修复信息（不含内部正文）。
    """

    tool_call_id: str
    name: str
    ok: bool
    content: Any = None
    error_message: str | None = None
    error_code: ErrorCode | None = None
    retryable: bool = False
    duration_seconds: float = 0.0
    attempt_count: int = 0
    details: dict[str, Any] | None = None
    reconciled: bool = False


def _actionable_errors(errors):
    """非空实参只有一个非空候选时，定位该分支内的错误，不替模型猜联合类型。"""
    for error in errors:
        branches = error.validator_value
        if (error.validator == "anyOf" and error.instance is not None
                and len(branches) == 2 and {"type": "null"} in branches):
            other = 1 - branches.index({"type": "null"})
            # jsonschema 已完成校验。只消费其错误树，不再次解析引用或回显实参。
            nested = [child for child in error.context
                      if child.schema_path and child.schema_path[0] == other]
            if nested:
                yield from nested
                continue
        yield error


def _error_sample(errors):
    """有限前瞻：同一数组字段的重复错误不能占满首屏。保留原实例路径。"""
    sample, repeated, seen = [], [], set()
    for error in islice(_actionable_errors(errors), 24):
        path = tuple(error.absolute_schema_path)
        if path in seen:
            if len(repeated) < 6:
                repeated.append(error)
        else:
            seen.add(path)
            sample.append(error)
        if len(sample) >= 5 and len(sample) + len(repeated) > 5:
            break
    return (sample + repeated)[:6]


def _contract_violation_message(tool_name: str, violations: list[dict], *, more: bool) -> str:
    """schema 违规的模型可见摘要：字段路径 + 约束 + 合法取值（有界）。

    泛化文案（"参数不符合完整契约"）不带定位，模型只能盲改重试；结构化
    violations 虽在 details 里，但摘要行让模型第一眼看到该改哪个字段。
    """
    rows = []
    for issue in violations[:3]:
        path = "/".join(str(part) for part in issue.get("path") or ()) or "(根)"
        row = f"{path} {issue.get('constraint', '?')}"
        expected = issue.get("expected")
        if expected is not None:
            row += f" 应为 {json.dumps(expected, ensure_ascii=False)[:80]}"
        extras = issue.get("unexpected_fields")
        if extras:
            row += f" 多余字段 {list(extras)[:4]}"
        rows.append(row)
    summary = "；".join(rows)
    count = "（仅列部分错误）" if more else (
        f"（共 {len(violations)} 项）" if len(violations) > 1 else "")
    return f"工具 {tool_name} 参数不符合完整契约{count}：{summary}"


class ToolExecutor:
    """按 ``tool_call_id`` 关联结果的最小工具执行器（内存测试实现）。

    输入采用完整 JSON Schema；校验先于 provider 和写入，可信执行上下文
    只由服务端注入。所有实际尝试记录耗时和次数。
    """

    def __init__(
        self,
        tools: list[AsyncTool],
        default_timeout_seconds: int,
        permission_provider: PermissionProvider | None = None,
        *,
        retry_factor: float = 2.0,
        retry_max_delay_seconds: float = 60.0,
    ) -> None:
        self._tools: dict[str, AsyncTool] = {t.descriptor.name: t for t in tools}
        self._default_timeout = default_timeout_seconds
        self._permission_provider = permission_provider
        if retry_factor <= 1.0 or retry_max_delay_seconds <= 0:
            raise ValueError("retry_factor 必须 >1，retry_max_delay_seconds 必须 >0")
        self._retry_factor = retry_factor
        self._retry_max_delay = retry_max_delay_seconds
        # func 签名缓存（可注入形参集合）——构造期一次检测。
        self._injectables: dict[str, frozenset[str]] = {
            t.descriptor.name: _declared_injectables(t.func)
            for t in tools
        }
        self._validators = {}
        for tool in tools:
            validator, _ = self._compile_tool(tool)
            self._validators[tool.descriptor.name] = validator

    def _compile_tool(self, tool: AsyncTool) -> tuple[Any, frozenset[str]]:
        """校验一份工具 schema 并编译校验器与可注入形参集合（单一实现）。"""
        schema = unfreeze_json(tool.descriptor.input_schema)
        self._reject_external_refs(schema)
        validator = validators.validator_for(schema)
        validator.check_schema(schema)
        return (validator(schema, format_checker=FormatChecker()),
                _declared_injectables(tool.func))

    @staticmethod
    def _reject_external_refs(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"$ref", "$dynamicRef"} and (not isinstance(item, str) or not item.startswith("#")):
                    raise ValueError("工具 schema 只能使用本地引用")
                ToolExecutor._reject_external_refs(item)
        elif isinstance(value, list):
            for item in value:
                ToolExecutor._reject_external_refs(item)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def register(self, tools: Sequence[AsyncTool]) -> None:
        """装配后追加可执行工具（例如延迟恢复的远端工具）；重名 fail-closed。"""
        items = tuple(tools)
        if not items:
            return
        names = [t.descriptor.name for t in items]
        if len(set(names)) != len(names) or any(name in self._tools for name in names):
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="工具执行器存在重复名称",
            )
        compiled = {tool.descriptor.name: self._compile_tool(tool) for tool in items}
        # 一次性换入新映射（同一事件循环内无 await 交错）。
        self._tools = {**self._tools, **{t.descriptor.name: t for t in items}}
        self._validators = {
            **self._validators,
            **{name: pair[0] for name, pair in compiled.items()},
        }
        self._injectables = {
            **self._injectables,
            **{name: pair[1] for name, pair in compiled.items()},
        }

    def _injectable(self, tool: AsyncTool) -> frozenset[str]:
        return self._injectables.get(tool.descriptor.name, frozenset())

    @staticmethod
    def _arguments(arguments, injectable, **scope):
        return {**dict(arguments), **{name: scope[name] for name in injectable}}

    async def reconcile_one(self, call, *, actor_user_id=None, thread_id=None, run_id=None,
                            execution_context=None, is_cancelled=None, timeout_seconds=None):
        """Query the trusted owner once; None means the outcome remains unknown."""
        def check_cancelled():
            if is_cancelled and is_cancelled():
                raise HarnessRuntimeError.from_error(code=ErrorCode.RUN_CANCELLED, message="结果核对已取消")
        check_cancelled()
        rejection = self.preflight(call, actor_user_id=actor_user_id)
        if rejection is not None:
            return rejection
        tool = self._tools[call.name]
        if tool.reconcile is None:
            return None
        timeout = tool.descriptor.timeout_seconds or self._default_timeout
        if timeout_seconds is not None:
            timeout = min(timeout, timeout_seconds)
        if timeout <= 0:
            raise HarnessRuntimeError.from_error(code=ErrorCode.RUN_LIMIT_EXCEEDED, message="结果核对没有剩余执行时间")
        kwargs = self._arguments(call.arguments, _declared_injectables(tool.reconcile), actor_user_id=actor_user_id,
            thread_id=thread_id, run_id=run_id, execution_context=execution_context, is_cancelled=is_cancelled)
        started = time.perf_counter()
        try:
            async with asyncio.timeout(timeout):
                outcome = await tool.reconcile(**kwargs)
            if time.perf_counter()-started > timeout:
                raise TimeoutError
            check_cancelled()
            if outcome is None:
                return None
            if not isinstance(outcome, ProvenToolOutcome):
                raise ValueError("Owner did not assert a proven outcome")
            content = outcome.content
            json.dumps(unfreeze_json(content), allow_nan=False)
        except HarnessRuntimeError:
            raise
        except Exception:
            raise HarnessRuntimeError.from_error(code=ErrorCode.CHECKPOINT_FAILURE,
                message="未能核实上次工具执行结果，已停止重复执行",
                details={"reason": "tool_reconciliation_failed"}) from None
        return ToolResult(tool_call_id=call.tool_call_id, name=call.name, ok=True, content=content,
                          duration_seconds=time.perf_counter()-started, attempt_count=0, reconciled=True)

    def get_descriptor(self, name: str) -> ToolDescriptor | None:
        tool = self._tools.get(name)
        return tool.descriptor if tool else None

    def _validate_input(self, tool: AsyncTool, arguments: Mapping[str, Any]) -> None:
        """Validate the entire JSON contract before any provider or mutation."""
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
        if any(name in arguments for name in _INJECTABLE_PARAMS):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                message="执行身份与会话上下文只能由服务端注入")
        try:
            json.dumps(unfreeze_json(arguments), allow_nan=False)
        except (ValueError, TypeError):
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                message="工具参数必须是合法 JSON") from None
        errors = self._validators[tool.descriptor.name].iter_errors(unfreeze_json(arguments))
        errors = _error_sample(errors)
        if errors:
            violations = []
            for error in errors[:5]:
                issue = {"path": [part if isinstance(part, int) else str(part)[:80]
                                  for part in list(error.absolute_path)[:8]],
                         "constraint": error.validator}
                # 只回传已公开 schema 中的有界约束，不回显 instance/message/堆栈。
                expected = error.validator_value
                if (error.validator in {"type", "enum", "required", "minimum", "maximum",
                        "minLength", "maxLength", "minItems", "maxItems", "format", "additionalProperties"}
                        and len(json.dumps(expected, ensure_ascii=False)) <= 300):
                    issue["expected"] = expected
                if (error.validator == "additionalProperties"
                        and isinstance(getattr(error, "instance", None), Mapping)
                        and isinstance(getattr(error, "schema", None), Mapping)):
                    declared = set((error.schema.get("properties") or {}).keys())
                    extras = sorted(str(key)[:80] for key in error.instance
                                    if key not in declared)[:8]
                    if extras:
                        # 只回传模型自己多传的字段名（有界），让“整项回填被拒”可一次修正。
                        issue["unexpected_fields"] = extras
                violations.append(issue)
            raise HarnessRuntimeError.from_error(code=ErrorCode.VALIDATION_ERROR,
                message=_contract_violation_message(tool.descriptor.name, violations, more=len(errors) > 5),
                details={"tool": tool.descriptor.name, "violations": violations,
                         "more_violations": len(errors) > 5,
                         "next_step": "按字段路径和 schema 约束修正参数（unexpected_fields 需移除或改用对应编辑工具）；需要完整参数说明时使用 search_tools。"})

    def preflight(self, call: ToolCallRequest, *, actor_user_id=None) -> ToolResult | None:
        """The same authorization/schema gate applies before execution and receipt reuse."""
        tool = self._tools.get(call.name)
        if tool is None or not tool.descriptor.available:
            return ToolResult(tool_call_id=call.tool_call_id, name=call.name, ok=False,
                error_message=f"工具不存在: {call.name}" if tool is None else f"工具不可用: {call.name}",
                retryable=tool is not None)
        permission = tool.descriptor.permission_required
        if permission is not None and (self._permission_provider is None or
                not self._permission_provider.has_permission(actor_user_id, permission)):
            return ToolResult(tool_call_id=call.tool_call_id, name=call.name, ok=False,
                error_message=f"无权调用工具: {call.name}（需要权限 {permission}）",
                error_code=ErrorCode.THREAD_FORBIDDEN, retryable=False)
        try:
            self._validate_input(tool, call.arguments)
        except HarnessRuntimeError as exc:
            details = {"executed": False, "impact": "该调用未执行，未产生任何修改。",
                       "next_step": "按工具契约修正参数后重试。", **(exc.error.details or {})}
            return ToolResult(tool_call_id=call.tool_call_id, name=call.name, ok=False,
                error_message=exc.error.message, error_code=exc.code,
                retryable=False, details=details)
        return None

    async def execute_one(
        self,
        call: ToolCallRequest,
        *,
        timeout_seconds: int | None = None,
        retry_limit: int = 0,
        retry_backoff_seconds: float = 1.0,
        retry_factor: float | None = None,
        retry_max_delay_seconds: float | None = None,
        actor_user_id: str | None = None,
        thread_id: str | None = None,
        execution_context: Mapping[str, Any] | None = None,
        run_id: str | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        deadline_seconds: float | None = None,
    ) -> ToolResult:
        """执行一次工具调用；timeout/retryable/关联键/授权全部在此集中。

        授权检查：若工具声明 ``permission_required``，执行前必须经
        ``PermissionProvider`` 判定通过；否则**不调用工具实现**、不产生成功
        TOOL_RESULT、不产生业务副作用，返回统一 ``THREAD_FORBIDDEN`` 错误。

        ``deadline_seconds`` 是本次调用（含重试与退避）可用的总时长：调用方
        传入 Run 剩余墙钟减去收尾预留，避免工具超时/重试链越过 Run 截止点，
        把本可体面收尾的 Run 拖成硬失败。每次尝试的超时取工具声明值与剩余
        总时长的较小者；总时长耗尽后不再发起新尝试。
        """
        rejection = self.preflight(call, actor_user_id=actor_user_id)
        if rejection is not None:
            return rejection
        tool = self._tools[call.name]
        limit = retry_limit if tool.descriptor.retryable else 0
        backoff = retry_backoff_seconds
        factor = retry_factor if retry_factor is not None else self._retry_factor
        max_delay = (retry_max_delay_seconds if retry_max_delay_seconds is not None
                     else self._retry_max_delay)
        timeout = timeout_seconds or tool.descriptor.timeout_seconds or self._default_timeout
        deadline_at = (time.perf_counter() + max(0.0, float(deadline_seconds))
                       if deadline_seconds is not None else None)

        kwargs = self._arguments(call.arguments, self._injectable(tool), actor_user_id=actor_user_id,
            thread_id=thread_id, run_id=run_id, execution_context=execution_context, is_cancelled=is_cancelled)

        def check_cancelled():
            # 内核的批次准入早于退避。每次实际派发前都要尊重后到的协作取消，
            # 并沿用 Run 取消路径，不能把未知的上次效果记作工具失败回执。
            if is_cancelled is not None and is_cancelled():
                raise HarnessRuntimeError.from_error(
                    code=ErrorCode.RUN_CANCELLED, message="Run 已被取消", run_id=run_id)

        last_error: Exception | None = None
        overall_started = time.perf_counter()
        attempts = 0
        for attempt in range(limit + 1):
            check_cancelled()
            if attempt > 0:
                delay = retry_delay_seconds(
                    attempt, initial=backoff, factor=factor, max_delay=max_delay,
                    key=call.tool_call_id or call.name,
                )
                if deadline_at is not None:
                    remaining = deadline_at - time.perf_counter()
                    if remaining <= 0.01:
                        last_error = TimeoutError(
                            f"工具重试超出本轮剩余时间: {call.name}")
                        break
                    delay = min(delay, remaining)
                await asyncio.sleep(delay)
                check_cancelled()
            attempt_timeout = timeout
            if deadline_at is not None:
                remaining = deadline_at - time.perf_counter()
                if remaining <= 0.01:
                    last_error = TimeoutError(
                        f"工具执行超出本轮剩余时间: {call.name}")
                    break
                attempt_timeout = min(float(timeout), remaining)
            attempts += 1
            try:
                content = await asyncio.wait_for(tool.func(**kwargs), timeout=attempt_timeout)
                return ToolResult(
                    tool_call_id=call.tool_call_id, name=call.name, ok=True,
                    content=content,
                    duration_seconds=time.perf_counter() - overall_started,
                    attempt_count=attempts,
                )
            except asyncio.TimeoutError:
                last_error = TimeoutError(f"工具超时({attempt_timeout}s): {call.name}")
            except HarnessRuntimeError as exc:
                # Preserve actionable domain failures (version conflict, invalid
                # reference, unavailable provider), not an opaque Python string.
                last_error = exc
                if not exc.retryable:
                    break
            except Exception as exc:  # noqa: BLE001 — 工具错误统一归一化为 TOOL_ERROR
                # 非领域异常可能携带用户正文。日志只记录异常类型和栈帧。
                import logging as _logging
                import traceback as _traceback
                _logging.getLogger("Agent.runtime.tooling.tools").error(
                    "tool %s raised unexpected exception: %s\n%s", call.name,
                    type(exc).__name__,
                    "".join(_traceback.format_tb(exc.__traceback__))[-2000:])
                last_error = exc
        if isinstance(last_error, HarnessRuntimeError):
            details = last_error.error.details
        elif not attempts:
            details = {"executed": False, "impact": "剩余时间不足，未执行调用。",
                       "next_step": "说明未完成的操作，等待用户继续。"}
        elif tool.descriptor.mutation_scope:
            details = {"mutation_scope": tool.descriptor.mutation_scope,
                       "impact": "写入结果未知，不能断言已保存或已回滚。",
                       "next_step": "先读取当前状态核实结果，避免重复写入。"}
        else:
            details = {"impact": "未取得可信结果。", "next_step": "使用其他可用证据，缺失的结果须标明未核实。"}
        return ToolResult(
            tool_call_id=call.tool_call_id, name=call.name, ok=False,
            error_message=(last_error.error.message if isinstance(last_error, HarnessRuntimeError)
                           else "工具处理超时" if isinstance(last_error, TimeoutError)
                           else "工具执行异常，未返回有效结果"),
            error_code=(last_error.code if isinstance(last_error, HarnessRuntimeError)
                        else ErrorCode.TOOL_ERROR),
            retryable=(last_error.retryable if isinstance(last_error, HarnessRuntimeError)
                       else tool.descriptor.retryable),
            duration_seconds=time.perf_counter() - overall_started,
            attempt_count=max(1, attempts),
            details=details,
        )

    async def execute_parallel(
        self,
        calls: list[ToolCallRequest],
        *,
        timeout_seconds: int | None = None,
        retry_limit: int = 0,
        retry_backoff_seconds: float = 1.0,
        retry_factor: float | None = None,
        retry_max_delay_seconds: float | None = None,
        actor_user_id: str | None = None,
        thread_id: str | None = None,
        execution_context: Mapping[str, Any] | None = None,
        run_id: str | None = None,
        is_cancelled: Callable[[], bool] | None = None,
        on_result: Callable[[ToolResult], None] | None = None,
    ) -> list[ToolResult]:
        """并行执行多个调用；结果按各自 ``tool_call_id`` 关联（乱序合法）。

        授权按调用独立判定：并行中一个无权限、一个有权限时，结果仍按
        ``tool_call_id`` 正确关联，不串线。
        """
        if not calls:
            return []
        async def execute_and_record(call):
            result = await self.execute_one(
                    call, timeout_seconds=timeout_seconds,
                    retry_limit=retry_limit,
                    retry_backoff_seconds=retry_backoff_seconds,
                    retry_factor=retry_factor,
                    retry_max_delay_seconds=retry_max_delay_seconds,
                    actor_user_id=actor_user_id,
                    thread_id=thread_id,
                    execution_context=execution_context,
                    run_id=run_id,
                    is_cancelled=is_cancelled,
                )
            if on_result:
                on_result(result)
            return result
        results = await asyncio.gather(*(execute_and_record(call) for call in calls))
        # 显式保证每个结果与其请求一一对应（不按返回顺序猜测归属）。
        by_id = {c.tool_call_id: r for c, r in zip(calls, results)}
        return [by_id[c.tool_call_id] for c in calls]
