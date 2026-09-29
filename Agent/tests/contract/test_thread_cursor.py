# -*- coding: utf-8 -*-
"""Thread 分页 cursor 编解码契约测试（B07-C3.1）。

cursor 是 keyset 排序位置的不透明指针：base64(JSON{updated_at, thread_id})。
所有非法输入（空白/畸形 base64/非法 JSON/错误字段集合/错误类型/非法时间/
非 canonical Thread ID/超长）统一 ValueError，由 API 层统一错误映射为
422 VALIDATION_ERROR。
"""

from datetime import datetime, timedelta, timezone

import pytest

from Agent.threads.thread_cursor import (
    CURSOR_MAX_LENGTH,
    decode_thread_cursor,
    encode_thread_cursor,
)

_TID = "00000000-0000-0000-0000-000000000001"
_T = datetime(2026, 1, 2, 3, 4, 5, 678900, tzinfo=timezone.utc)


class TestCursorRoundTrip:
    def test_encode_decode_round_trip(self):
        cursor = encode_thread_cursor(_T, _TID)
        decoded = decode_thread_cursor(cursor)
        assert decoded[0] == _T
        assert decoded[1] == _TID

    def test_encoded_cursor_is_opaque_ascii(self):
        cursor = encode_thread_cursor(_T, _TID)
        # 不透明指针：不含明文时间/ID 片段
        assert cursor.isascii()
        assert "2026" not in cursor
        assert _TID not in cursor
        assert len(cursor) < CURSOR_MAX_LENGTH


class TestCursorRejections:
    """非法 cursor 全部 ValueError（API 层映射 422）。"""

    @pytest.mark.parametrize(
        "cursor",
        [
            "",               # 空白
            "   ",            # 纯空白
            "not-base64!!",   # 非 base64 字符
            "AAAA",           # base64 合法但内容非 JSON
            "e30",            # JSON 但为 {}（缺字段）
            None,             # 非 str
        ],
    )
    def test_malformed(self, cursor):
        with pytest.raises(ValueError):
            decode_thread_cursor(cursor)

    def test_extra_field(self):
        import base64
        import json

        payload = json.dumps({
            "updated_at": _T.isoformat(),
            "thread_id": _TID,
            "user_id": "u1",  # 多余字段：拒绝（防止借 cursor 夹带过滤条件）
        })
        with pytest.raises(ValueError):
            decode_thread_cursor(base64.b64encode(payload.encode()).decode())

    def test_wrong_value_type(self):
        import base64
        import json

        payload = json.dumps({"updated_at": 123, "thread_id": _TID})
        with pytest.raises(ValueError):
            decode_thread_cursor(base64.b64encode(payload.encode()).decode())

    def test_naive_datetime(self):
        import base64
        import json

        payload = json.dumps({
            "updated_at": "2026-01-02T03:04:05",  # 无时区
            "thread_id": _TID,
        })
        with pytest.raises(ValueError):
            decode_thread_cursor(base64.b64encode(payload.encode()).decode())

    def test_invalid_datetime_string(self):
        import base64
        import json

        payload = json.dumps({"updated_at": "not-a-time", "thread_id": _TID})
        with pytest.raises(ValueError):
            decode_thread_cursor(base64.b64encode(payload.encode()).decode())

    @pytest.mark.parametrize(
        "thread_id",
        [
            "thread_0123456789",                              # 非 canonical 形态
            "00000000-0000-0000-0000-00000000000G",           # 非 hex
            "00000000-0000-0000-0000-000000000001extra",      # 超长尾巴
            "UPPER-0000-0000-0000-000000000001",              # 非 UUID 形态
        ],
    )
    def test_non_canonical_thread_id(self, thread_id):
        import base64
        import json

        payload = json.dumps({
            "updated_at": _T.isoformat(), "thread_id": thread_id,
        })
        with pytest.raises(ValueError):
            decode_thread_cursor(base64.b64encode(payload.encode()).decode())

    def test_oversized_cursor(self):
        import base64
        import json

        payload = json.dumps({
            "updated_at": _T.isoformat(), "thread_id": _TID,
        }) + "x" * CURSOR_MAX_LENGTH
        cursor = base64.b64encode(payload.encode()).decode()
        assert len(cursor) > CURSOR_MAX_LENGTH
        with pytest.raises(ValueError):
            decode_thread_cursor(cursor)


class TestEncodeGuards:
    def test_encode_rejects_naive_datetime(self):
        with pytest.raises(ValueError):
            encode_thread_cursor(datetime(2026, 1, 2), _TID)

    def test_encode_rejects_non_canonical_thread_id(self):
        with pytest.raises(ValueError):
            encode_thread_cursor(_T, "thread_0123456789")

    def test_isoformat_round_trip_preserves_microseconds(self):
        later = _T + timedelta(microseconds=1)
        a = decode_thread_cursor(encode_thread_cursor(_T, _TID))
        b = decode_thread_cursor(encode_thread_cursor(later, _TID))
        assert a[0] < b[0]


class TestCursorTimeNormalization:
    """B07-C3.1 修复反例：时间键统一规范化 UTC。

    MySQL 端以 UTC ISO 字符串做 keyset 字典序比较，同一瞬间的非 UTC
    offset 表示若不规范化，字典序与时间序错乱会导致分页重复/遗漏。
    """

    @staticmethod
    def _handmade_cursor(updated_at_iso: str) -> str:
        import base64
        import json

        payload = json.dumps({"updated_at": updated_at_iso, "thread_id": _TID})
        return base64.b64encode(payload.encode("utf-8")).decode("ascii")

    def test_same_instant_offsets_decode_identically(self):
        # 同一瞬间：UTC、+08:00、-05:00 三种表示必须解析到同一 keyset 位置
        same_instant = [
            "2026-01-02T03:04:05.678900+00:00",
            "2026-01-02T11:04:05.678900+08:00",
            "2026-01-01T22:04:05.678900-05:00",
        ]
        decoded = [
            decode_thread_cursor(self._handmade_cursor(iso)) for iso in same_instant
        ]
        assert decoded[0] == decoded[1] == decoded[2]
        assert decoded[0][1] == _TID

    def test_decode_normalizes_to_utc(self):
        decoded = decode_thread_cursor(
            self._handmade_cursor("2026-01-02T11:04:05.678900+08:00")
        )
        assert decoded[0].tzinfo is timezone.utc
        assert decoded[0].utcoffset() == timedelta(0)
        assert decoded[0] == _T

    def test_offset_cursor_is_valid_not_rejected(self):
        # 非 UTC offset 是合法输入（规范化而非拒绝）
        cursor = self._handmade_cursor("2026-01-02T11:04:05.678900+08:00")
        assert decode_thread_cursor(cursor)[0] == _T

    def test_encode_normalizes_offset_input(self):
        # 编码端同样规范化：非 UTC 输入与同瞬间 UTC 输入编码结果逐字节一致
        plus8 = datetime(2026, 1, 2, 11, 4, 5, 678900, tzinfo=timezone(timedelta(hours=8)))
        assert plus8 == _T  # 同一瞬间
        assert encode_thread_cursor(plus8, _TID) == encode_thread_cursor(_T, _TID)

    def test_normalization_keeps_keyset_ordering(self):
        # 规范化不改变先后关系：不同瞬间的相对次序保持
        earlier = decode_thread_cursor(
            self._handmade_cursor("2026-01-02T01:04:05.678900+08:00")
        )[0]  # = 2026-01-01T17:04:05.678900Z
        assert earlier < _T
