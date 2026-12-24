# -*- coding: utf-8 -*-
"""日志脱敏助手（mask_email / mask_ip）的边界契约测试。

固化现状行为（宽松解析 + 调用方入口校验），防止后续改动静默改变
日志脱敏口径；断言与 utils.py docstring 描述的解析规则一一对应。
"""
from django.test import SimpleTestCase

from heritage_api.utils import mask_email, mask_ip


class MaskEmailContractTests(SimpleTestCase):
    """mask_email 的解析边界（按首个 @ 分割，宽松不拒绝）。"""

    def test_standard_email_keeps_first_char_and_domain(self):
        self.assertEqual(mask_email('user@example.com'), 'u***@example.com')

    def test_missing_local_part_returns_masked_domain(self):
        # '@' 开头（无 local part）不返回 '***'，而是保留域名
        self.assertEqual(mask_email('@example.com'), '***@example.com')

    def test_multiple_at_signs_split_at_first(self):
        # 多个 '@' 不拒绝，按首个 '@' 分割，剩余部分并入 domain
        self.assertEqual(mask_email('a@b@c'), 'a***@b@c')

    def test_no_at_sign_returns_placeholder(self):
        self.assertEqual(mask_email('not-an-email'), '***')

    def test_empty_and_none_return_placeholder(self):
        self.assertEqual(mask_email(''), '***')
        self.assertEqual(mask_email(None), '***')


class MaskIpContractTests(SimpleTestCase):
    """mask_ip 的解析边界（仅验 4 段纯数字，不校验数值范围）。"""

    def test_standard_ipv4_keeps_first_two_octets(self):
        self.assertEqual(mask_ip('203.0.113.45'), '203.0.*.*')

    def test_out_of_range_numeric_octets_still_masked(self):
        # 只验 isdigit，不校验 0-255：越界数字段同样按 IPv4 形态掩码
        self.assertEqual(mask_ip('1.2.3.999'), '1.2.*.*')

    def test_ipv6_returns_placeholder(self):
        self.assertEqual(mask_ip('fe80::1'), '***')

    def test_empty_and_none_return_placeholder(self):
        self.assertEqual(mask_ip(''), '***')
        self.assertEqual(mask_ip(None), '***')
