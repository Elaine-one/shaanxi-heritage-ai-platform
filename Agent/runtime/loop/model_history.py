# -*- coding: utf-8 -*-
"""有序、Run 内模型消息历史的 JSON checkpoint 投影。

历史只包含本次 Run 实际发生的模型/工具/交互往返，不是 Thread Transcript，
也不执行摘要或裁剪。运行时上下文生命周期 owner 在其上派生模型视图，
ContextAssembler 负责启动装配，二者均不反写原始执行归档。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from ..model import ToolCallRequest
from ..tools import ToolResult

__all__ = [
    "assistant_entry",
    "compact_history_entries",
    "decode_history_messages",
    "history_chars",
    "history_from_state",
    "interaction_entry",
    "legacy_entries",
    "research_record_id",
    "system_note_entry",
    "tool_call_signature",
    "tool_exchange_entry",
]


def tool_call_signature(call: Mapping[str, Any], *, max_arguments: int = 3,
                        max_argument_chars: int = 40) -> str:
    """工具调用的稳定、有界签名（名称 + 有界参数）。

    只用于"是否已经查过同一件事"的进度判断与省略注展示：不是业务分类，
    也不参与工具授权。参数按 JSON 规范化后截断，保证相同调用生成相同
    签名，且长查询不会把状态撑大。
    """
    name = str(call.get("name") or "tool")
    arguments = call.get("arguments")
    if not isinstance(arguments, Mapping) or not arguments:
        return name
    parts = []
    for key, value in list(arguments.items())[:max_arguments]:
        rendered = json.dumps(value, ensure_ascii=False, default=str)
        if len(rendered) > max_argument_chars:
            rendered = rendered[:max_argument_chars - 3] + "..."
        parts.append(f"{key}={rendered}")
    return f"{name}({', '.join(parts)})"


def research_record_id(result: Mapping[str, Any]) -> str | None:
    """真实工具结果里的研究记录 ID（``capture_research_tool`` 的生产形态）。

    生产包装把状态放在 ``research_record_status`` 下；早期投影只读顶层
    ``record_id``，导致省略注里的引用全部为 null，模型无法回读已查事实
    （真机 2026-10-24：重复检索 53/60 次）。顶层形式仍兼容读取。
    """
    content = result.get("content")
    if not isinstance(content, Mapping):
        return None
    status = content.get("research_record_status")
    if isinstance(status, Mapping):
        record_id = status.get("record_id")
        if isinstance(record_id, str) and record_id:
            return record_id
    record_id = content.get("record_id")
    return record_id if isinstance(record_id, str) and record_id else None


def history_from_state(state: Mapping[str, Any], *, decode_call, decode_result) -> list[dict[str, Any]]:
    """读取新有序历史；仅旧 checkpoint 缺字段时投影其现存 legacy 尾部。"""
    if "model_history" in state:
        history = state.get("model_history")
        if not isinstance(history, list) or any(not isinstance(item, Mapping) for item in history):
            raise ValueError("模型历史状态非法")
        return [dict(item) for item in history]
    return legacy_entries(
        interaction_history=state.get("interaction_history") or [],
        prior_tool_calls=tuple(
            decode_call(item) for item in (state.get("prior_tool_calls") or [])
        ),
        pending_tool_results=tuple(
            decode_result(item) for item in (state.get("pending_tool_results") or [])
        ),
    )


def decode_history_messages(entries: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """验证历史 entry，并投影为不依赖 Provider 类型的有序消息 envelope。"""
    messages: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise ValueError("模型历史 entry 非映射")
        kind = entry.get("kind")
        content = entry.get("content", "")
        if not isinstance(content, str):
            raise ValueError("模型历史正文非法")
        if kind == "assistant":
            if content:
                messages.append({"role": "assistant", "content": content, **_continuation_fields(entry)})
            continue
        if kind == "system_note":
            # 运行时控制信息不是用户新发言；伪装 user 会切断同轮供应方续传。
            if not isinstance(content, str) or not content.strip():
                raise ValueError("模型系统提示正文非法")
            messages.append({
                "role": "system",
                "content": "【系统提示】" + content,
            })
            continue
        if kind == "interaction":
            prompt, answer = entry.get("prompt"), entry.get("answer")
            if not isinstance(prompt, str) or not prompt or not isinstance(answer, str):
                raise ValueError("模型交互历史非法")
            if content:
                messages.append({"role": "assistant", "content": content})
            messages.extend((
                {"role": "assistant", "content": prompt},
                {"role": "user", "content": answer},
            ))
            continue
        if kind != "tool_exchange":
            raise ValueError("模型历史类型非法")
        raw_calls, raw_results = entry.get("calls"), entry.get("results")
        if not isinstance(raw_calls, list) or not raw_calls or not isinstance(raw_results, list):
            raise ValueError("模型工具历史格式非法")
        calls: dict[str, dict[str, Any]] = {}
        for raw in raw_calls:
            if not isinstance(raw, Mapping):
                raise ValueError("模型工具调用格式非法")
            call_id, name, arguments = raw.get("tool_call_id"), raw.get("name"), raw.get("arguments")
            if (not isinstance(call_id, str) or not call_id or not isinstance(name, str)
                    or not name or not isinstance(arguments, Mapping) or call_id in calls):
                raise ValueError("模型工具调用信封非法")
            calls[call_id] = {
                "tool_call_id": call_id,
                "name": name,
                "arguments": dict(arguments),
            }
        results: dict[str, Mapping[str, Any]] = {}
        for raw in raw_results:
            if not isinstance(raw, Mapping):
                raise ValueError("模型工具结果格式非法")
            call_id, name, ok = raw.get("tool_call_id"), raw.get("name"), raw.get("ok")
            if (not isinstance(call_id, str) or not call_id or not isinstance(name, str)
                    or not name or not isinstance(ok, bool) or call_id in results
                    or call_id not in calls or calls[call_id]["name"] != name):
                raise ValueError("模型工具结果信封非法")
            results[call_id] = raw
        if set(calls) != set(results):
            raise ValueError("模型工具调用/结果不完整")
        messages.append({
            "role": "assistant",
            "content": content,
            "tool_calls": list(calls.values()),
            **_continuation_fields(entry),
        })
        for call_id, call in calls.items():
            result = results[call_id]
            rendered = (
                json.dumps(result.get("content"), ensure_ascii=False, default=str)
                if result["ok"]
                else result.get("error_message") or "工具执行失败"
            )
            if not result["ok"] and isinstance(result.get("details"), Mapping):
                # 结构化修复信息属于安全错误契约；模型需要它才能补证/重试，
                # 不能只留下概括文案（D1 真实失败即因此无从修复）。
                rendered = f"{rendered}\n" + json.dumps(
                    dict(result["details"]), ensure_ascii=False, default=str)
            if not isinstance(rendered, str):
                raise ValueError("模型工具结果正文非法")
            messages.append({
                "role": "tool",
                "content": rendered,
                "tool_call_id": call_id,
                "tool_name": call["name"],
            })
    return messages


def _continuation_fields(entry):
    continuation = entry.get("continuation")
    if continuation is None:
        return {}
    if (not isinstance(continuation, Mapping) or set(continuation) != {"reasoning_content"}
            or not isinstance(continuation["reasoning_content"], str)):
        raise ValueError("模型续传状态非法")
    return {"reasoning_content": continuation["reasoning_content"]}


def assistant_entry(content: str, *, continuation=None) -> dict[str, Any]:
    """一次不含工具调用的 assistant 消息。"""
    return {"kind": "assistant", "content": str(content),
            **({"continuation": continuation} if continuation is not None else {})}


def system_note_entry(content: str) -> dict[str, Any]:
    """循环护栏的系统提示（静默收尾护栏专用；投影为带标签 user 消息）。"""
    return {"kind": "system_note", "content": str(content)}


def history_chars(entries: Sequence[Mapping[str, Any]]) -> int:
    """历史体量估算（JSON 字符数；token 与中文占比相关，仅作触发阈值）。"""
    return sum(
        len(json.dumps(entry, ensure_ascii=False, default=str))
        for entry in entries
    )


def compact_history_entries(
    entries: Sequence[Mapping[str, Any]], *,
    keep_recent_tool_exchanges: int = 4,
) -> list[dict[str, Any]]:
    """把较老的工具轮压缩为可见叙述（确定性规则，不编造任何事实）。

    工具轮的调用/结果 JSON 只服务当轮决策——其产出已体现在紧随其后的
    可见回答与草稿更新里，留档意义随轮次老化递减，而每步重读它们正是
    输入雪球的主因（2026-10-18 二次分析：失败 run 每步增量 8K→40K）。
    规则（对模型决策无损）：

    - interaction / assistant / system_note 条目原样保留（会话主干）；
    - 从最新往回保留最近 ``keep_recent_tool_exchanges`` 轮完整信封；
    - 更早的工具轮：非空 content 转为 assistant 条目（模型当时说的话
      用户已看到，叙述留档），空 content 直接省略。
    """
    tool_indexes = [
        index for index, entry in enumerate(entries)
        if entry.get("kind") == "tool_exchange"
    ]
    keep = set(tool_indexes[-keep_recent_tool_exchanges:])
    compacted: list[dict[str, Any]] = []
    for index, entry in enumerate(entries):
        if index in keep or entry.get("kind") != "tool_exchange":
            compacted.append(dict(entry))
            continue
        content = str(entry.get("content") or "")
        if content:
            compacted.append(assistant_entry(content))
    return compacted


def interaction_entry(
    *, content: str, prompt: str, answer: str
) -> dict[str, Any]:
    """完整的 assistant 提问/用户回答往返，保持真实消息顺序。"""
    return {
        "kind": "interaction",
        "content": str(content),
        "prompt": str(prompt),
        "answer": str(answer),
    }


def tool_exchange_entry(
    *, content: str, calls: Sequence[ToolCallRequest], results: Sequence[ToolResult], continuation=None
) -> dict[str, Any]:
    """一个完整的 assistant tool-call 轮及其结果；不接受不完整/错配轮次。"""
    calls_by_id: dict[str, ToolCallRequest] = {}
    for call in calls:
        if not isinstance(call, ToolCallRequest) or not call.tool_call_id:
            raise ValueError("工具历史调用信封非法")
        if call.tool_call_id in calls_by_id:
            raise ValueError("工具历史调用 ID 重复")
        calls_by_id[call.tool_call_id] = call

    results_by_id: dict[str, ToolResult] = {}
    for result in results:
        if not isinstance(result, ToolResult) or not result.tool_call_id:
            raise ValueError("工具历史结果信封非法")
        if result.tool_call_id in results_by_id:
            raise ValueError("工具历史结果 ID 重复")
        call = calls_by_id.get(result.tool_call_id)
        if call is None or call.name != result.name:
            raise ValueError("工具历史调用与结果不匹配")
        results_by_id[result.tool_call_id] = result
    if set(calls_by_id) != set(results_by_id):
        raise ValueError("工具历史调用与结果不完整")

    return {
        "kind": "tool_exchange",
        "content": str(content),
        **({"continuation": continuation} if continuation is not None else {}),
        "calls": [
            {
                "tool_call_id": call.tool_call_id,
                "name": call.name,
                "arguments": call.arguments,
            }
            for call in calls
        ],
        "results": [
            {
                "tool_call_id": result.tool_call_id,
                "name": result.name,
                "ok": result.ok,
                "content": result.content,
                "error_message": result.error_message,
                "error_code": (
                    result.error_code.value if result.error_code else None
                ),
                "retryable": result.retryable,
                "duration_seconds": result.duration_seconds,
                "details": result.details,
                **({"reconciled": True} if result.reconciled else {}),
            }
            for result in results
        ],
    }


def legacy_entries(
    *,
    interaction_history: Sequence[Mapping[str, Any]],
    prior_tool_calls: Sequence[ToolCallRequest],
    pending_tool_results: Sequence[ToolResult],
) -> list[dict[str, Any]]:
    """将旧 checkpoint 确实保留的历史字段迁入新格式。

    旧格式没有跨轮顺序元数据，兼容投影只保留它实际存下的问答和最近一轮
    工具调用，不推断或伪造更早消息。旧 Provider 的可见顺序为 Q/A 后接最近
    工具轮，因此沿用该可见顺序完成过渡。
    """
    entries = [
        interaction_entry(
            content="",
            prompt=str(item.get("prompt") or ""),
            answer=str(item.get("answer") or ""),
        )
        for item in interaction_history
        if isinstance(item, Mapping)
    ]
    if prior_tool_calls or pending_tool_results:
        entries.append(tool_exchange_entry(
            content="", calls=prior_tool_calls, results=pending_tool_results
        ))
    return entries

