# -*- coding: utf-8 -*-
"""维护本次 Run 中模型、工具和用户回答的有序交换记录。

检查点保存完整交换。上下文构造从这些记录派生模型输入，用户界面读取
独立的对话记录。工具调用和结果按工具名与调用 ID 配对。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from Agent.runtime.models.model import ToolCallRequest
from Agent.runtime.tooling.tools import ToolResult

__all__ = [
    "assistant_entry",
    "decode_history_messages",
    "history_from_state",
    "interaction_entry",
    "legacy_entries",
    "research_record_id",
    "system_note_entry",
    "tool_call_signature",
    "tool_exchange_entry",
]


#: 判重时真正决定「查的是不是同一件事」的参数字段（按工具）。
#: read_thread_research 分页双参数须区分：offset=记录条数分页（原样入键，
#: 翻页即不同页）、text_offset=单条正文字符分页（按 2000 字符分桶：
#: 同页重读算重复、续读下一页不算）。
_SIGNATURE_KEY_FIELDS: dict[str, tuple[str, ...]] = {
    "read_thread_research": (
        "record_ids", "query_text", "targets", "tool_name", "target_date",
        "view", "fields", "offset", "text_offset",
    ),
    "read_working_draft": (),
}
#: 其余工具的显著字段回退集（按此序取交集；都缺时用全参数）。
_SALIENT_FIELDS = ("query", "keywords", "city", "location", "record_ids",
                   "heritage_id", "origin", "destination", "mode", "path", "url")


def tool_call_signature(call: Mapping[str, Any]) -> str:
    """工具调用的稳定签名：名称 + 显著参数规范化摘要的哈希。

    只用于"是否已经查过同一件事"的进度判断与省略注展示：不是业务
    分类，也不参与工具授权。参数按 JSON 规范化（键序无关）后取
    哈希，相同调用必同签名；长参数在摘要中截断但哈希用全量，
    后段不同的长查询不会误判为重复。
    """
    name = str(call.get("name") or "tool")
    arguments = call.get("arguments")
    if not isinstance(arguments, Mapping) or not arguments:
        return name
    key_fields = _SIGNATURE_KEY_FIELDS.get(name)
    if key_fields is None:
        present = tuple(k for k in _SALIENT_FIELDS if k in arguments)
        key_fields = present or tuple(arguments.keys())
    subset = {k: arguments[k] for k in key_fields if k in arguments}
    if name == "read_thread_research" and isinstance(subset.get("text_offset"), int) \
            and not isinstance(subset.get("text_offset"), bool):
        subset["text_offset"] = subset["text_offset"] // 2000
    canonical = json.dumps(subset, ensure_ascii=False, sort_keys=True, default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    parts = []
    for key in sorted(subset)[:3]:
        rendered = json.dumps(subset[key], ensure_ascii=False, sort_keys=True, default=str)
        if len(rendered) > 40:
            rendered = rendered[:37] + "..."
        parts.append(f"{key}={rendered}")
    summary = ", ".join(parts)
    return f"{name}({summary})#{digest}" if summary else f"{name}#{digest}"


def research_record_id(result: Mapping[str, Any]) -> str | None:
    """读取研究记录 ID，优先使用捕获状态，也支持已有结果的顶层字段。"""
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


def decode_history_messages(entries: Sequence[Mapping[str, Any]], *,
                            supplied_tools: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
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
            # 指令级别由消息角色承担（Responses 侧映射为 developer），正文
            # 原样传递：加「【系统提示】」式前缀会被模型视为夹带指令而拒绝。
            if not isinstance(content, str) or not content.strip():
                raise ValueError("模型系统提示正文非法")
            messages.append({"role": "system", "content": content})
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
            value = result.get("content")
            # 本次请求已附带完整工具声明。只在模型视图删去同名工具的重复定义，
            # 保留发现顺序、其他字段和原始检查点，未附带的工具仍保留参数说明。
            if (supplied_tools and result["ok"] and call["name"] == "search_tools"
                    and isinstance(value, Mapping) and isinstance(value.get("matches"), (list, tuple))):
                value = {**value, "matches": [
                    {k: v for k, v in row.items() if k not in {"description", "input_schema"}}
                    if isinstance(row, Mapping) and isinstance(row.get("name"), str)
                    and row["name"] in supplied_tools else row
                    for row in value["matches"]]}
                if (value.get("spilled") and value["matches"]
                        and all(isinstance(row, Mapping) and isinstance(row.get("name"), str)
                                and row["name"] in supplied_tools
                                for row in value["matches"])):
                    # 预览是被截断的同一组 schema；只省略本次已完整披露的副本。
                    value.pop("preview", None)
            rendered = (
                json.dumps(value, ensure_ascii=False, default=str)
                if result["ok"]
                else result.get("error_message") or "工具执行失败"
            )
            if not result["ok"] and isinstance(result.get("details"), Mapping):
                # 保留受控错误细节，供模型据此补证或修正调用参数。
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
    """保存运行时提示，在模型输入中投影为带标签的消息。"""
    return {"kind": "system_note", "content": str(content)}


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

