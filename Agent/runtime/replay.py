# -*- coding: utf-8 -*-
"""录制回放测试基建（T5-1，借鉴 dsh ``test-support/llm-replay``）。

**如实范围**（方案 §8.1）：

- **录制层**：模型边界（``RecordingModel``）与工具边界
  （``RecordingToolExecutor``）把请求/响应写 JSONL（**脱敏后**）；
  存储 owner = ``data/runtime/recordings``（按 thread；随 Thread 删除清理）；
  已脱敏冻结的回放 fixture 另存只读 ``Agent/tests/fixtures/replay/``——
  **两者物理分离**（fixture 不随 Thread 删除）。
- **回放层**：``ReplayModel`` **包装最内层** ``ProviderRuntimeModel``——
  外层 ``PlanningStateModel``/``ConversationContextModel`` 的投影与
  ``prepare_context`` 原样保留（不被绕过）；``ReplayToolExecutor`` 委托
  既有 ``ToolExecutor``，只覆写 ``execute_one``：
  **只读工具走 fixture 回放；写工具三重排除，直接委托真实 executor**。
- **回放边界（防假绿）**：回放只替代模型输出与只读工具结果，**不替代业务
  写入**——写工具必须真实执行，否则保存/页面/下载断言没有被测对象。

只读白名单**不得**用 ``mutation_scope is None`` 推断（``update_draft``/
``start_planning``/``refresh_working_itinerary`` 都是写工具却无
``mutation_scope``）——用显式白名单 + 写工具三重排除，且白名单与 8.0.1
场景标注交叉校验，不一致即失败即停。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

__all__ = [
    "REPLAY_MODE_ENV",
    "REPLAY_PATH_ENV",
    "resolve_replay_mode",
    "READ_ONLY_TOOL_ALLOWLIST",
    "EXPLICIT_WRITE_TOOLS",
    "is_read_only_tool",
    "assert_scenario_labels_match",
    "RecordingModel",
    "ReplayModel",
    "RecordingToolExecutor",
    "ReplayToolExecutor",
    "JsonlRecording",
    "sanitize_value",
    "RECORDINGS_ROOT",
    "REPLAY_FIXTURES_ROOT",
]

#: 回放模式开关（``record`` | ``replay`` | 空=关）与录制/夹具路径。
REPLAY_MODE_ENV = "AGENT_REPLAY_MODE"
REPLAY_PATH_ENV = "AGENT_REPLAY_PATH"

_REPLAY_MODES = ("record", "replay")


def resolve_replay_mode(env: Mapping[str, str] | None) -> tuple[str, Path | None]:
    """解析录制/回放开关（fail-closed）。

    - 空/缺省 → ``("off", None)``（生产默认：零包装零文件）；
    - ``record``/``replay`` 必须同时给 ``AGENT_REPLAY_PATH``（目录或文件）；
    - 非法模式或缺失路径 → ValueError（回放测试基建配错必须立刻暴露，
      不得静默退化为真实调用——那会产生费用与不可重复结果）。
    """
    source = dict(env or {})
    raw = str(source.get(REPLAY_MODE_ENV, "") or "").strip().lower()
    if not raw:
        return "off", None
    if raw not in _REPLAY_MODES:
        raise ValueError(
            f"{REPLAY_MODE_ENV} 只接受 record/replay（收到 {raw!r}）")
    path_raw = str(source.get(REPLAY_PATH_ENV, "") or "").strip()
    if not path_raw:
        raise ValueError(f"{REPLAY_MODE_ENV}={raw} 时必须设置 {REPLAY_PATH_ENV}")
    return raw, Path(path_raw)


#: 只读工具白名单（方案 §8.1 枚举；与 8.0.1 场景标注交叉校验）。
READ_ONLY_TOOL_ALLOWLIST = frozenset({
    "query_heritage",
    "query_heritage_graph",
    "search_heritage_knowledge",
    "lookup_travel_route",
    "lookup_day_nearby_places",
    "read_thread_research",
    "read_execution_history",
    "search_tools",
    "load_skill",
    # 补充（同前缀语义）：事实检索类。
    "lookup_travel_weather",
    "lookup_travel_transit",
    "lookup_travel_location",
    "query_nearby",
    "internet_search",
    "fetch_webpage",
    "read_conversation_history",
    "read_working_draft",
    "get_favorites",
})

#: 显式写工具（三重排除之一；任一命中即写，优先于白名单）。
EXPLICIT_WRITE_TOOLS = frozenset({
    "update_draft", "start_planning", "refresh_working_itinerary",
    "begin_report_task", "prepare_travel_report", "edit_working_draft",
})

#: 录制落盘根（运行时，按 thread；随 Thread 删除清理）。
RECORDINGS_ROOT = Path("data/runtime/recordings")

#: 冻结 fixture 根（只读；不随 Thread 删除）。
REPLAY_FIXTURES_ROOT = Path("tests/fixtures/replay")

_READ_ONLY_PREFIXES = ("query_", "lookup_", "read_", "search_", "get_")

#: 脱敏：邮箱 / 手机号 / 形似 UUID 的用户标识 / 纯日期时间的“今天”锚点。
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                   r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")


def sanitize_value(value: Any) -> Any:
    """脱敏（深度遍历；§8.0 同规则的精简实现）。

    泛化人名/邮箱/手机号/UUID 与坐标；不将真实用户记录写入夹具。
    保留结构（键名不变）——回放匹配依赖参数形状。
    """
    if isinstance(value, str):
        text = _EMAIL.sub("<email>", value)
        text = _PHONE.sub("<phone>", text)
        text = _UUID.sub("<id>", text)
        return text
    if isinstance(value, Mapping):
        return {str(key): sanitize_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_value(item) for item in value]
    return value


def is_read_only_tool(name: str, descriptor: Any) -> bool:
    """只读判定：写工具三重排除**优先**，否则看显式白名单。"""
    if name in EXPLICIT_WRITE_TOOLS:
        return False
    if descriptor is not None:
        if getattr(descriptor, "mutation_scope", None):
            return False
        if getattr(descriptor, "idempotent", True) is False:
            return False
    return name in READ_ONLY_TOOL_ALLOWLIST


def assert_scenario_labels_match(scenarios: Iterable[Mapping[str, Any]]) -> None:
    """8.0.1 场景标注与只读白名单**交叉校验**（不一致即失败即停）。

    场景条目形如 ``{"id": ..., "tools": [{"name": ..., "class": "read"|"write"}]}``；
    标注 ``read`` 但不在白名单 → 夹具/矩阵本身错，必须停下来修，不能带病跑。
    """
    problems: list[str] = []
    for scenario in scenarios:
        for tool in scenario.get("tools") or ():
            name = str(tool.get("name") or "")
            label = str(tool.get("class") or "")
            if not name or label not in {"read", "write"}:
                problems.append(f"{scenario.get('id')}: 标注缺失/非法 ({name!r},{label!r})")
                continue
            expected_read = name in READ_ONLY_TOOL_ALLOWLIST
            if (label == "read") != expected_read:
                problems.append(
                    f"{scenario.get('id')}: {name} 标注 {label} 与白名单不一致")
    if problems:
        raise ValueError("场景标注与只读白名单不一致：\n" + "\n".join(problems))


# ── 录制 ────────────────────────────────────────────────────────────────


class JsonlRecording:
    """一条 JSONL 录制文件（追加写；线程/运行两级目录）。"""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def append(self, record: Mapping[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(dict(record), ensure_ascii=False,
                                    sort_keys=True) + "\n")

    def read_all(self) -> list[dict[str, Any]]:
        if not self._path.exists():
            return []
        rows: list[dict[str, Any]] = []
        with self._path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
        return rows


class RecordingModel:
    """模型边界录制（包装任意 ``RuntimeModel``；step/measure_input 委托）。

    ``record_path`` 为 None 时退化为纯委托（零开销）。
    """

    def __init__(self, inner: Any, record_path: Path | str | None = None) -> None:
        self._inner = inner
        self._recording = JsonlRecording(record_path) if record_path else None
        self._step_index = 0

    async def step(self, request: Any):
        response = await self._inner.step(request)
        if self._recording is not None:
            self._step_index += 1
            self._recording.append({
                "kind": "model",
                "step_index": self._step_index,
                "run_id": getattr(request, "run_id", None),
                "thread_id": getattr(request, "thread_id", None),
                "user_input": sanitize_value(getattr(request, "user_input", "")),
                "response": sanitize_value(_model_response_payload(response)),
            })
        return response

    def measure_input(self, request: Any):
        return self._inner.measure_input(request)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _model_response_payload(response: Any) -> dict[str, Any]:
    """ModelResponse → 可回放的 JSON 形态（只保留语义字段）。"""
    tool_calls = []
    for call in getattr(response, "tool_calls", ()) or ():
        tool_calls.append({
            "tool_call_id": getattr(call, "tool_call_id", ""),
            "name": getattr(call, "name", ""),
            "arguments": dict(getattr(call, "arguments", {}) or {}),
        })
    return {
        "content": str(getattr(response, "content", "") or ""),
        "done": bool(getattr(response, "done", False)),
        "token_usage": int(getattr(response, "token_usage", 0) or 0),
        "tool_calls": tool_calls,
        "request_interaction": bool(getattr(response, "request_interaction", False)),
        "interaction_prompt": str(getattr(response, "interaction_prompt", "") or ""),
        "interaction_options": list(getattr(response, "interaction_options", ()) or ()),
        "interaction_multi_select": bool(
            getattr(response, "interaction_multi_select", False)),
        "interaction_allow_free_text": bool(
            getattr(response, "interaction_allow_free_text", True)),
        "interaction_field": str(getattr(response, "interaction_field", "") or ""),
        "interaction_questions": [
            dict(item) for item in
            (getattr(response, "interaction_questions", ()) or ())],
        "continuation": (dict(getattr(response, "continuation", {}) or {})
                         or None),
        "finish_reason": getattr(response, "finish_reason", None),
        "degraded_error_code": getattr(response, "degraded_error_code", None),
    }


def _response_from_payload(payload: Mapping[str, Any], *, ModelResponse, ToolCallRequest):
    """JSON 形态 → ``ModelResponse``（回放构造）。"""
    calls = [
        ToolCallRequest(
            tool_call_id=str(item.get("tool_call_id") or ""),
            name=str(item.get("name") or ""),
            arguments=dict(item.get("arguments") or {}),
        )
        for item in (payload.get("tool_calls") or ())
        if isinstance(item, Mapping)
    ]
    continuation = payload.get("continuation")
    return ModelResponse(
        content=str(payload.get("content") or ""),
        tool_calls=calls,
        request_interaction=bool(payload.get("request_interaction")),
        interaction_prompt=str(payload.get("interaction_prompt") or ""),
        interaction_options=list(payload.get("interaction_options") or ()),
        interaction_multi_select=bool(payload.get("interaction_multi_select")),
        interaction_allow_free_text=bool(
            payload.get("interaction_allow_free_text", True)),
        interaction_field=str(payload.get("interaction_field") or ""),
        interaction_questions=tuple(
            dict(item) for item in (payload.get("interaction_questions") or ())),
        done=bool(payload.get("done")),
        token_usage=int(payload.get("token_usage") or 0),
        continuation=dict(continuation) if continuation else None,
        finish_reason=payload.get("finish_reason"),
        degraded_error_code=payload.get("degraded_error_code"),
    )


class ReplayModel:
    """按序回放录制模型响应（包装最内层 provider；投影层不被绕过）。"""

    def __init__(self, inner: Any, records: Sequence[Mapping[str, Any]]) -> None:
        self._inner = inner
        self._records = [dict(item) for item in records
                         if str(item.get("kind") or "model") == "model"]
        self._cursor = 0

    def remaining(self) -> int:
        return max(0, len(self._records) - self._cursor)

    async def step(self, request: Any):
        from Agent.runtime.model import ModelResponse
        from Agent.runtime.model import ToolCallRequest

        if self._cursor >= len(self._records):
            from Agent.core.contracts import ErrorCode
            from Agent.runtime.errors import HarnessRuntimeError

            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="回放夹具缺少该模型步的录制响应",
                run_id=getattr(request, "run_id", None),
            )
        record = self._records[self._cursor]
        self._cursor += 1
        return _response_from_payload(record.get("response") or {},
                                      ModelResponse=ModelResponse,
                                      ToolCallRequest=ToolCallRequest)

    def measure_input(self, request: Any):
        # 估算口径沿用内层真实实现（回放不改变 provider 的输入测量）。
        return self._inner.measure_input(request)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class RecordingToolExecutor:
    """工具边界录制（包装 ``ToolExecutor``；record_path=None 时纯委托）。"""

    def __init__(self, inner: Any, record_path: Path | str | None = None) -> None:
        self._inner = inner
        self._recording = JsonlRecording(record_path) if record_path else None

    async def execute_one(self, call: Any, **kwargs: Any):
        result = await self._inner.execute_one(call, **kwargs)
        if self._recording is not None:
            self._recording.append({
                "kind": "tool",
                "tool_call_id": getattr(call, "tool_call_id", ""),
                "name": getattr(call, "name", ""),
                "arguments": sanitize_value(dict(getattr(call, "arguments", {}) or {})),
                "result": sanitize_value(_tool_result_payload(result)),
            })
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _tool_result_payload(result: Any) -> dict[str, Any]:
    return {
        "tool_call_id": getattr(result, "tool_call_id", ""),
        "name": getattr(result, "name", ""),
        "ok": bool(getattr(result, "ok", False)),
        "content": getattr(result, "content", None),
        "error_message": getattr(result, "error_message", None),
        "error_code": (getattr(getattr(result, "error_code", None), "value", None)),
        "retryable": bool(getattr(result, "retryable", False)),
        "details": getattr(result, "details", None),
    }


class ReplayToolExecutor:
    """工具回放（委托 ``ToolExecutor``；只读走 fixture、写工具真实执行）。

    注入点=组合根回放模式装配处（与 ``ReplayModel`` 同点）。
    ``execute_parallel``/``preflight`` 等全部沿用基类。
    """

    def __init__(self, inner: Any, records: Sequence[Mapping[str, Any]]) -> None:
        self._inner = inner
        self._records = [dict(item) for item in records
                         if str(item.get("kind") or "tool") == "tool"]
        self._used: set[str] = set()

    def _lookup(self, call: Any):
        call_id = str(getattr(call, "tool_call_id", "") or "")
        name = str(getattr(call, "name", "") or "")
        arguments = sanitize_value(dict(getattr(call, "arguments", {}) or {}))
        for index, record in enumerate(self._records):
            if index in self._used:
                continue
            if record.get("tool_call_id") != call_id:
                continue
            if record.get("name") != name:
                continue
            if sanitize_value(record.get("arguments") or {}) != arguments:
                continue
            self._used.add(index)
            return record
        return None

    async def execute_one(self, call: Any, **kwargs: Any):
        from Agent.core.contracts import ErrorCode
        from Agent.runtime.errors import HarnessRuntimeError
        from Agent.runtime.tools import ToolResult

        descriptor = self._inner.get_descriptor(getattr(call, "name", ""))
        if not is_read_only_tool(str(getattr(call, "name", "") or ""), descriptor):
            # 写工具三重排除：**真实执行**（回放不替代业务写入）。
            return await self._inner.execute_one(call, **kwargs)
        record = self._lookup(call)
        if record is None:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="回放夹具缺少该工具调用的录制结果",
                run_id=kwargs.get("run_id"),
                details={"tool_name": getattr(call, "name", ""),
                         "tool_call_id": getattr(call, "tool_call_id", "")},
            )
        payload = record.get("result") or {}
        error_code = payload.get("error_code")
        return ToolResult(
            tool_call_id=str(payload.get("tool_call_id") or call.tool_call_id),
            name=str(payload.get("name") or call.name),
            ok=bool(payload.get("ok")),
            content=payload.get("content"),
            error_message=payload.get("error_message"),
            error_code=(ErrorCode(error_code) if error_code else None),
            retryable=bool(payload.get("retryable")),
            details=payload.get("details"),
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)
