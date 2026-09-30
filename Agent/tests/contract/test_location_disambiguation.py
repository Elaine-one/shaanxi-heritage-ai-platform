# -*- coding: utf-8 -*-
"""地点歧义消解契约测试（B07-C21）：确定性打分 + 模型仲裁 adapter。

固化三层消歧语义（用户裁定方向：AI 应当自己判断有把握的歧义，而不是
把所有歧义都推回用户）：

- 确定性打分（``disambiguate_candidates``）：行政区层级为主信号
  （name 与 admin_region 相等 ⇒ 市/省级；高德 adapter 的 name 是
  formatted_address 完整串），行程省份一致为辅信号；**唯一最高分且
  >0 才自动选定**，并列/全零一律不定；
- 模型仲裁（``ModelLocationArbiter``）：打分定不了时在给定候选下标内
  挑选；任何异常/越界/非整数输出一律 None（如实呈现歧义，绝不猜）；
- 判定依据中文说明可复核（写入候选假设，用户可推翻）。

不触网；模型经 fake 补全函数驱动。
"""

import asyncio

import pytest

from Agent.domain.itinerary.travel_planning import (
    LocationPrecision,
    LocationRef,
    LocationSource,
)
from Agent.domain.itinerary.location_disambiguation import (
    PLATFORM_DEFAULT_PROVINCE,
    disambiguate_candidates,
    is_province_name,
    province_of,
)
from Agent.infrastructure.travel.location_arbiter import ModelLocationArbiter


def _candidate(name, admin_region, *, lon="108.94", lat="34.34"):
    return LocationRef(
        raw_text="西安", name=name, longitude=lon, latitude=lat,
        admin_region=admin_region, precision=LocationPrecision.EXACT,
        source=LocationSource.PROVIDER,
    )


# 高德对「西安」的真实候选形态（formatted_address + province+city）：
# 地级市候选的 name 与 admin_region 相等；同名区县多出下级区名。
_XIAN_CANDIDATES = (
    _candidate("陕西省西安市", "陕西省西安市"),
    _candidate("黑龙江省牡丹江市西安区", "黑龙江省牡丹江市", lon="129.6", lat="44.5"),
    _candidate("吉林省辽源市西安区", "吉林省辽源市", lon="125.1", lat="42.9"),
)


class TestProvinceOf:
    def test_normal_province(self):
        assert province_of("陕西省西安市") == "陕西省"

    def test_municipality(self):
        # 直辖市：province 与 city 同名（北京市北京市），前缀即省级。
        assert province_of("北京市北京市") == "北京市"
        assert province_of("北京市") == "北京市"

    def test_autonomous_region(self):
        assert province_of("内蒙古自治区鄂尔多斯市") == "内蒙古自治区"

    def test_empty(self):
        assert province_of("") == ""
        assert province_of("   ") == ""


class TestIsProvinceName:
    """省级名谓词：裸市名与直辖市同形（province_of 返回整串），必须区分。

    真实缺陷（冒烟复现）：主库 region 是裸市名（``宝鸡市``），
    ``province_of`` 把它当省份投票 → ``city=宝鸡市`` 查「西安」→
    高德 status=0。只有真正的省级名才可作省份提示。
    """

    def test_province_suffix(self):
        assert is_province_name("陕西省") is True
        assert is_province_name("广东省") is True

    def test_autonomous_region_suffix(self):
        assert is_province_name("内蒙古自治区") is True
        assert is_province_name("广西壮族自治区") is True

    def test_municipality_names(self):
        assert is_province_name("北京市") is True
        assert is_province_name("上海市") is True
        assert is_province_name("天津市") is True
        assert is_province_name("重庆市") is True

    def test_bare_city_name_is_not_province(self):
        # province_of("宝鸡市") == "宝鸡市"（与直辖市同形）——谓词必须
        # 拒绝它，否则会被当作省份提示。
        assert is_province_name("宝鸡市") is False
        assert is_province_name("延安市") is False

    def test_city_prefixed_string_is_not_province(self):
        assert is_province_name("西安市碑林区") is False

    def test_blank_is_not_province(self):
        assert is_province_name("") is False
        assert is_province_name("   ") is False


class TestDisambiguateCandidates:

    def test_xian_resolves_to_city_level_candidate(self):
        """同名市辖区与地级市并存：自动判地级市（不推回用户）。"""
        decision = disambiguate_candidates(_XIAN_CANDIDATES)
        assert decision.resolved
        assert decision.location is _XIAN_CANDIDATES[0]
        assert "地级市级别" in decision.reason
        assert "陕西省" in decision.reason

    def test_tie_is_not_resolved(self):
        """两个同层级同省候选并列：不任选（交仲裁或用户）。"""
        candidates = (
            _candidate("陕西省西安市", "陕西省西安市"),
            _candidate("陕西省咸阳市", "陕西省咸阳市"),
        )
        decision = disambiguate_candidates(candidates)
        assert not decision.resolved
        assert decision.location is None

    def test_all_zero_scores_not_resolved(self):
        """全零分（非市级且省份都不一致）：不任选。"""
        candidates = (
            _candidate("黑龙江省牡丹江市西安区", "黑龙江省牡丹江市"),
            _candidate("吉林省辽源市西安区", "吉林省辽源市"),
        )
        decision = disambiguate_candidates(candidates, province_hint="四川省")
        assert not decision.resolved

    def test_province_hint_breaks_hierarchy_tie(self):
        """同为区县级、仅省份一致者胜（辅信号）。"""
        candidates = (
            _candidate("陕西省西安市碑林区", "陕西省西安市"),
            _candidate("吉林省辽源市西安区", "吉林省辽源市"),
        )
        decision = disambiguate_candidates(candidates)
        assert decision.resolved
        assert decision.location is candidates[0]

    def test_default_province_used_when_hint_missing(self):
        """无行程省份提示时辅信号退化为平台默认省份（陕西省）：
        同层级区县候选中，默认省份内者胜。"""
        candidates = (
            _candidate("陕西省西安市碑林区", "陕西省西安市"),
            _candidate("吉林省辽源市西安区", "吉林省辽源市"),
        )
        decision = disambiguate_candidates(candidates, province_hint="")
        assert decision.resolved
        assert decision.location is candidates[0]

    def test_single_or_empty_candidates_no_op(self):
        assert not disambiguate_candidates(()).resolved
        assert not disambiguate_candidates(
            (_XIAN_CANDIDATES[0],)).resolved

    def test_non_locationref_items_ignored(self):
        decision = disambiguate_candidates(
            (None, *_XIAN_CANDIDATES))  # type: ignore[arg-type]
        assert decision.resolved
        assert decision.location is _XIAN_CANDIDATES[0]


class TestModelLocationArbiter:
    """模型兜底仲裁：只在给定候选内挑选；失败一律 None。"""

    def _arbiter_with(self, reply):
        class _Complete:
            def __init__(self, reply):
                self._reply = reply
                self.prompts: list[str] = []

            async def __call__(self, prompt, *, system=""):
                self.prompts.append(prompt)
                if isinstance(self._reply, Exception):
                    raise self._reply
                return self._reply

        completer = _Complete(reply)
        return ModelLocationArbiter(completer), completer

    def test_selects_given_index(self):
        arbiter, completer = self._arbiter_with('{"index": 1, "reason": "坐标更近"}')
        index = asyncio.run(arbiter.choose_candidate(
            _XIAN_CANDIDATES,
            context={"raw_text": "西安", "province_hint": "陕西省"},
        ))
        assert index == 1
        # prompt 列出了全部候选与原文（模型只能在此范围内选）
        assert len(completer.prompts) == 1
        assert "西安" in completer.prompts[0]
        for candidate in _XIAN_CANDIDATES:
            assert candidate.name in completer.prompts[0]

    def test_out_of_range_index_is_none(self):
        arbiter, _ = self._arbiter_with('{"index": 3}')
        assert asyncio.run(arbiter.choose_candidate(
            _XIAN_CANDIDATES, context={})) is None

    def test_negative_index_is_none(self):
        arbiter, _ = self._arbiter_with('{"index": -1}')
        assert asyncio.run(arbiter.choose_candidate(
            _XIAN_CANDIDATES, context={})) is None

    def test_bool_index_is_none(self):
        arbiter, _ = self._arbiter_with('{"index": true}')
        assert asyncio.run(arbiter.choose_candidate(
            _XIAN_CANDIDATES, context={})) is None

    def test_non_json_reply_is_none(self):
        arbiter, _ = self._arbiter_with("我认为是第二个")
        assert asyncio.run(arbiter.choose_candidate(
            _XIAN_CANDIDATES, context={})) is None

    def test_model_exception_is_none(self):
        arbiter, _ = self._arbiter_with(RuntimeError("模型超时"))
        assert asyncio.run(arbiter.choose_candidate(
            _XIAN_CANDIDATES, context={})) is None

    def test_fewer_than_two_candidates_is_none(self):
        arbiter, _ = self._arbiter_with('{"index": 0}')
        assert asyncio.run(arbiter.choose_candidate(
            (_XIAN_CANDIDATES[0],), context={})) is None
