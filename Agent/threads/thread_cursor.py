# -*- coding: utf-8 -*-
"""Thread 历史列表分页 cursor（B07-C3.1）。

cursor 是 keyset 排序位置的不透明指针：携带稳定排序键 ``(updated_at,
thread_id)``,仅编码/解码，不携带过滤条件，任何内容都不得拼进 SQL
（MySQL 实现一律参数化）。时间键统一规范化为 UTC（``timezone.utc``）：
MySQL 端以 UTC ISO 字符串做 keyset 字典序比较，只有统一 UTC 才能保证
字典序与时间序一致；同一瞬间的不同 offset 表示（如 ``+00:00`` 与
``+08:00``）必须收敛到同一 keyset 位置。所有非法输入（空白、畸形
base64、非法 JSON、错误字段集合、错误类型、非法时间、无时区时间、
非 canonical Thread ID、超长）一律 ``ValueError``，由 API 层映射为
统一 422 语义。
"""

from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime, timezone

from Agent.core.contracts.identities import validate_id

__all__ = ["CURSOR_MAX_LENGTH", "decode_thread_cursor", "encode_thread_cursor"]

#: cursor 序列化后的最大长度（正常编码 ≈ 110 字符，超长即判定畸形）。
CURSOR_MAX_LENGTH = 512

_CURSOR_FIELDS = {"updated_at", "thread_id"}


def encode_thread_cursor(updated_at: datetime, thread_id: str) -> str:
    """把 keyset 位置 ``(updated_at, thread_id)`` 编码为不透明 cursor。

    时间键规范化为 UTC 后编码，保证编码输出形态统一（``+00:00`` 后缀），
    与 MySQL 端存储的 UTC ISO 字符串同构。
    """
    validate_id("thread_id", thread_id)
    if updated_at.tzinfo is None:
        raise ValueError("updated_at 必须带时区")
    normalized = updated_at.astimezone(timezone.utc)
    payload = json.dumps(
        {"updated_at": normalized.isoformat(), "thread_id": thread_id},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return base64.b64encode(payload.encode("utf-8")).decode("ascii")


def decode_thread_cursor(cursor: str) -> tuple[datetime, str]:
    """解码并严格校验 cursor，返回 ``(updated_at, thread_id)``。

    时间键规范化为 UTC：同一瞬间的不同 offset 表示解析到完全相同的
    返回值，保证 InMemory（datetime 比较）与 MySQL（UTC ISO 字符串
    字典序比较）双实现 keyset 语义一致。

    错误消息面向请求者回显（只描述格式要求，不含内部细节）；非法输入
    统一抛 ``ValueError``。
    """
    if not isinstance(cursor, str) or not cursor.strip():
        raise ValueError("cursor 不能为空白")
    if len(cursor) > CURSOR_MAX_LENGTH:
        raise ValueError("cursor 超长")
    try:
        raw = base64.b64decode(cursor, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("cursor 不是合法的 base64 编码") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("cursor 内容不是合法 JSON") from exc
    if not isinstance(payload, dict) or set(payload) != _CURSOR_FIELDS:
        raise ValueError("cursor 字段集合必须恰为 updated_at 与 thread_id")
    updated_at_raw, thread_id = payload["updated_at"], payload["thread_id"]
    if not isinstance(updated_at_raw, str) or not isinstance(thread_id, str):
        raise ValueError("cursor 字段类型错误")
    try:
        updated_at = datetime.fromisoformat(updated_at_raw)
    except ValueError as exc:
        raise ValueError("cursor 的 updated_at 不是合法时间") from exc
    if updated_at.tzinfo is None:
        raise ValueError("cursor 的 updated_at 必须带时区")
    updated_at = updated_at.astimezone(timezone.utc)
    try:
        validate_id("thread_id", thread_id)
    except ValueError as exc:
        raise ValueError("cursor 的 thread_id 不是 canonical Thread ID") from exc
    return updated_at, thread_id
