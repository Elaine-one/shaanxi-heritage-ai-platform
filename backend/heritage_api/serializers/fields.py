# -*- coding: utf-8 -*-
"""Serializer 严格正整数 ID 字段。

DRF 3.17 的 ``IntegerField`` 会接受 ``1.0``/``"1.0"``/``"01"`` 等隐式
数值表示，``PrimaryKeyRelatedField`` 还会把 ``1.9``/``1.0``/``"01"``
交给 ORM 截断成 1；两者都不满足严格 ID 契约。本模块复用
``utils.parse_positive_int_id``，统一拒绝 bool、float、前导零、
空白/符号字符串及非标量结构。
"""
from rest_framework import serializers

from ..utils import parse_positive_int_id


class StrictPositiveIntIDField(serializers.IntegerField):
    """严格正整数 ID 字段；非法输入沿用 IntegerField 的 invalid 错误格式。"""

    def to_internal_value(self, data):
        # 与 DRF IntegerField 保持一致的超长字符串防线
        if isinstance(data, str) and len(data) > self.MAX_STRING_LENGTH:
            self.fail('max_string_length')
        parsed = parse_positive_int_id(data)
        if parsed is None:
            self.fail('invalid')
        return parsed


class StrictPositiveIDRelatedField(serializers.PrimaryKeyRelatedField):
    """严格正整数外键关联字段；先校验原始输入，再执行主键存在性查询。"""

    def to_internal_value(self, data):
        parsed = parse_positive_int_id(data)
        if parsed is None:
            self.fail('incorrect_type', data_type=type(data).__name__)
        return super().to_internal_value(parsed)
