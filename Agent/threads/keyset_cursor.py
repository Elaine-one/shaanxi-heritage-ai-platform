# -*- coding: utf-8 -*-
"""通用 keyset 分页 cursor（B07-C14 GET /plans 引入）。

cursor 是 keyset 排序位置的不透明指针：携带稳定排序键
``(timestamp, entity_id)``，仅编码/解码，不携带过滤条件，任何内容都
不得拼进 SQL（MySQL 实现一律参数化）。时间键统一规范化为 UTC
（``timezone.utc``）：MySQL 端以 UTC ISO 字符串做 keyset 字典序比较，
只有统一 UTC 才能保证字典序与时间序一致。所有非法输入（空白、畸形
base64、非法 JSON、错误字段集合、错误类型、非法时间、无时区时间、
超长）一律 ``ValueError``，由 API 层映射为统一 422 语义。

与 :mod:`Agent.threads.thread_cursor`（threads 历史列表专用，字段绑定
Thread ID canonical 校验）同一模式；本模块字段通用（``ts``/``id``），
供 plan 列表等非 Thread 排序键复用。两者不互相替代：Thread cursor 的
ID 前缀校验是既有契约，保持不动。
"""

from __future__ import annotations

import base64
import binascii
import json
from datetime import datetime, timezone

__all__ = ["KEYSET_CURSOR_MAX_LENGTH", "decode_keyset_cursor", "encode_keyset_cursor"]

#: cursor 序列化后的最大长度（正常编码 ≈ 100 字符，超长即判定畸形）。
KEYSET_CURSOR_MAX_LENGTH = 512

_CURSOR_FIELDS = {"ts", "id"}


def encode_keyset_cursor(timestamp: datetime, entity_id: str) -> str:
    """把 keyset 位置 ``(timestamp, entity_id)`` 编码为不透明 cursor。

    时间键规范化为 UTC 后编码，保证编码输出形态统一（``+00:00`` 后缀），
    与 MySQL 端存储的 UTC ISO 字符串同构。
    """
    if not isinstance(entity_id, str) or not entity_id:
        raise ValueError("entity_id 必须是非空字符串")
    if timestamp.tzinfo is None:
        raise ValueError("timestamp 必须带时区")
    normalized = timestamp.astimezone(timezone.utc)
    payload = json.dumps(
        {"ts": normalized.isoformat(), "id": entity_id},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return base64.b64encode(payload.encode("utf-8")).decode("ascii")


def decode_keyset_cursor(cursor: str) -> tuple[datetime, str]:
    """解码并严格校验 cursor，返回 ``(timestamp, entity_id)``。

    时间键规范化为 UTC：同一瞬间的不同 offset 表示解析到完全相同的
    返回值，保证 InMemory（datetime 比较）与 MySQL（UTC ISO 字符串
    字典序比较）双实现 keyset 语义一致。

    错误消息面向请求者回显（只描述格式要求，不含内部细节）；非法输入
    统一抛 ``ValueError``。
    """
    if not isinstance(cursor, str) or not cursor.strip():
        raise ValueError("cursor 不能为空白")
    if len(cursor) > KEYSET_CURSOR_MAX_LENGTH:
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
        raise ValueError("cursor 字段集合必须恰为 ts 与 id")
    ts_raw, entity_id = payload["ts"], payload["id"]
    if not isinstance(ts_raw, str) or not isinstance(entity_id, str):
        raise ValueError("cursor 字段类型错误")
    if not entity_id:
        raise ValueError("cursor 的 id 不能为空")
    try:
        timestamp = datetime.fromisoformat(ts_raw)
    except ValueError as exc:
        raise ValueError("cursor 的 ts 不是合法时间") from exc
    if timestamp.tzinfo is None:
        raise ValueError("cursor 的 ts 必须带时区")
    return timestamp.astimezone(timezone.utc), entity_id
