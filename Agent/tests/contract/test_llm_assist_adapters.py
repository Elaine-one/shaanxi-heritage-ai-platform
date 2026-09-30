# -*- coding: utf-8 -*-
"""模型辅助 adapter 契约测试（B07-C21）——ModelTextCompleter /
ModelLocationArbiter / ModelItineraryNarrator。

这些 adapter 的共同边界：

- 纯文本、零工具（不产生副作用，不占 Run 生命周期）；
- 失败一律降级为 ``None`` / 空态（增强步骤，不阻塞生成）；
- 仲裁严格限定候选内选择；叙述只承载可读性文本，无来源内容仅进
  ``unverified``。

全部用例离线运行：模型以 fake 注入，不依赖真实 Provider。
"""

import asyncio
import json

import pytest

from Agent.domain.itinerary.travel_planning import (
    ItineraryNarration,
    LocationPrecision,
    LocationRef,
    LocationSource,
)
from Agent.infrastructure.llm import (
    ModelItineraryNarrator,
    ModelStreamTextCompleter,
    ModelTextCompleter,
)
from Agent.infrastructure.travel.location_arbiter import ModelLocationArbiter
from Agent.runtime.model_provider import ModelCallResult
from _travel_planning_fakes import make_itinerary, make_location


class FakeProvider:
    """``ModelProvider`` 最小替身：回放固定文本并记录请求。"""

    def __init__(self, content="", error=None):
        self.content = content
        self.error = error
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return ModelCallResult(content=self.content)


class FakeComplete:
    """``complete`` 函数替身（arbiter/narrator 注入形态）。"""

    def __init__(self, content="", error=None):
        self.content = content
        self.error = error
        self.prompts = []
        self.systems = []

    async def __call__(self, prompt, *, system=""):
        self.prompts.append(prompt)
        self.systems.append(system)
        if self.error is not None:
            raise self.error
        return self.content


# ── ModelTextCompleter ────────────────────────────────────────────────────

class TestModelTextCompleter:

    def test_returns_content_and_sends_zero_tools(self):
        provider = FakeProvider("文本")
        completer = ModelTextCompleter(provider)
        assert completer.available is True
        out = asyncio.run(completer("问题", system="角色"))
        assert out == "文本"
        request = provider.requests[0]
        assert request.tools == ()
        assert [m.role for m in request.messages] == ["system", "user"]
        assert request.messages[1].content == "问题"

    def test_no_system_message_when_absent(self):
        provider = FakeProvider("ok")
        asyncio.run(ModelTextCompleter(provider)("问题"))
        assert [m.role for m in provider.requests[0].messages] == ["user"]

    def test_provider_failure_propagates(self):
        completer = ModelTextCompleter(FakeProvider(error=RuntimeError("上游失败")))
        with pytest.raises(RuntimeError):
            asyncio.run(completer("问题"))

    def test_non_str_content_becomes_empty(self):
        provider = FakeProvider()
        provider.content = None
        out = asyncio.run(ModelTextCompleter(provider)("问题"))
        assert out == ""

    def test_aclose_does_not_close_injected_provider(self):
        provider = FakeProvider()
        asyncio.run(ModelTextCompleter(provider).aclose())
        assert len(provider.requests) == 0  # provider 无 close 被调用


# ── ModelStreamTextCompleter ──────────────────────────────────────────────

class StreamingFakeProvider:
    """``stream()`` 形态的最小替身：分块回放文本并记录请求。"""

    def __init__(self, chunks=(), error=None):
        self.chunks = list(chunks)
        self.error = error
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        for chunk in self.chunks:
            yield chunk


class TestModelStreamTextCompleter:

    def test_joins_text_deltas_and_sends_zero_tools(self):
        from Agent.runtime.model_provider import ModelStreamTextDelta

        provider = StreamingFakeProvider(chunks=(
            ModelStreamTextDelta(text='{"a"'),
            ModelStreamTextDelta(text=': 1}'),
        ))
        out = asyncio.run(
            ModelStreamTextCompleter(provider)("问题", system="角色"))
        assert out == '{"a": 1}'
        request = provider.requests[0]
        assert request.tools == ()
        assert [m.role for m in request.messages] == ["system", "user"]

    def test_non_delta_frames_ignored(self):
        from Agent.runtime.model_provider import ModelStreamTextDelta

        provider = StreamingFakeProvider(chunks=("杂散帧", ModelStreamTextDelta(text="文本")))
        out = asyncio.run(ModelStreamTextCompleter(provider)("问题"))
        assert out == "文本"  # 只有 ModelStreamTextDelta 进入结果

    def test_provider_failure_propagates(self):
        provider = StreamingFakeProvider(error=RuntimeError("上游失败"))
        with pytest.raises(RuntimeError):
            asyncio.run(ModelStreamTextCompleter(provider)("问题"))


# ── ModelLocationArbiter ──────────────────────────────────────────────────

def _xian_candidates():
    return (
        LocationRef(
            raw_text="西安", name="西安市", longitude="108.94",
            latitude="34.34", admin_region="陕西省西安市",
            precision=LocationPrecision.EXACT, source=LocationSource.PROVIDER,
        ),
        LocationRef(
            raw_text="西安", name="西安区", longitude="129.6",
            latitude="44.58", admin_region="黑龙江省牡丹江市西安区",
            precision=LocationPrecision.EXACT, source=LocationSource.PROVIDER,
        ),
    )


class TestModelLocationArbiter:

    def test_selects_index_within_candidates(self):
        complete = FakeComplete(json.dumps({"index": 0, "reason": "地级市"}))
        index = asyncio.run(ModelLocationArbiter(complete).choose_candidate(
            _xian_candidates(),
            context={"raw_text": "西安", "province_hint": "陕西省"},
        ))
        assert index == 0
        # prompt 携带候选与上下文（模型只在该范围内做选择）。
        assert "陕西省西安市" in complete.prompts[0]
        assert "黑龙江省牡丹江市西安区" in complete.prompts[0]
        assert "陕西省" in complete.prompts[0]
        assert complete.systems[0]

    def test_single_candidate_skips_model(self):
        complete = FakeComplete(json.dumps({"index": 0, "reason": "r"}))
        index = asyncio.run(ModelLocationArbiter(complete).choose_candidate(
            _xian_candidates()[:1], context={"raw_text": "西安"},
        ))
        assert index is None
        assert complete.prompts == []  # 无歧义不发起模型调用

    def test_sentinel_minus_one_is_no_decision(self):
        complete = FakeComplete(json.dumps({"index": -1, "reason": "无法判断"}))
        index = asyncio.run(ModelLocationArbiter(complete).choose_candidate(
            _xian_candidates(), context={},
        ))
        assert index is None

    def test_out_of_range_index_rejected(self):
        complete = FakeComplete(json.dumps({"index": 5, "reason": "r"}))
        index = asyncio.run(ModelLocationArbiter(complete).choose_candidate(
            _xian_candidates(), context={},
        ))
        assert index is None

    def test_non_json_output_rejected(self):
        complete = FakeComplete("我认为是第一个")
        index = asyncio.run(ModelLocationArbiter(complete).choose_candidate(
            _xian_candidates(), context={},
        ))
        assert index is None

    def test_model_failure_degrades_to_none(self):
        complete = FakeComplete(error=RuntimeError("超时"))
        index = asyncio.run(ModelLocationArbiter(complete).choose_candidate(
            _xian_candidates(), context={},
        ))
        assert index is None

    def test_non_integer_index_rejected(self):
        complete = FakeComplete(json.dumps({"index": "0", "reason": "r"}))
        index = asyncio.run(ModelLocationArbiter(complete).choose_candidate(
            _xian_candidates(), context={},
        ))
        assert index is None


# ── ModelItineraryNarrator ────────────────────────────────────────────────

def _narration_payload(**overrides):
    payload = {
        "overview": "以传统舞蹈为主线的两日行程。",
        "days": [
            {"day_index": 1, "title": "首日抵达", "note": "上午出发，午后到达。"},
            {"day_index": 2, "title": "深度体验", "note": "全天体验与返程。"},
        ],
        "stops": [
            {"heritage_id": "heritage-1", "highlight": "鼓点刚健。",
             "tip": "穿运动鞋。"},
            {"heritage_id": "heritage-2", "highlight": "皮影雕刻精细。",
             "tip": "预留动手环节时间。"},
        ],
        "unverified": ["建议晚餐尝试老字号泡馍（价格请自行核实）。"],
    }
    payload.update(overrides)
    return payload


class TestModelItineraryNarrator:

    def test_narrates_from_skeleton(self):
        complete = FakeComplete(json.dumps(_narration_payload(), ensure_ascii=False))
        narration = asyncio.run(
            ModelItineraryNarrator(complete).narrate(make_itinerary())
        )
        assert isinstance(narration, ItineraryNarration)
        assert narration.overview == "以传统舞蹈为主线的两日行程。"
        assert [d.day_index for d in narration.days] == [1, 2]
        assert narration.stops[0].heritage_id == "heritage-1"
        assert narration.unverified[0].endswith("核实）。")
        # 骨架进入 prompt：天数、项目、出发地一个不少。
        assert "行程天数：2 天" in complete.prompts[0]
        assert "heritage_id=heritage-1" in complete.prompts[0]

    def test_blocked_candidate_skips_model(self):
        complete = FakeComplete(json.dumps(_narration_payload()))
        base = make_itinerary()
        blocked = make_itinerary()
        from dataclasses import replace as dc_replace
        blocked = dc_replace(blocked, days=())
        narration = asyncio.run(
            ModelItineraryNarrator(complete).narrate(blocked)
        )
        assert narration is None
        assert complete.prompts == []

    def test_unknown_ids_dropped_not_fabricated(self):
        payload = _narration_payload(
            stops=[{"heritage_id": "ghost-9", "highlight": "不存在", "tip": ""},
                   {"heritage_id": "heritage-1", "highlight": "真看点", "tip": ""}],
            days=[{"day_index": 99, "title": "幽灵日", "note": ""},
                  {"day_index": 2, "title": "真实日", "note": "真实导读"}],
        )
        complete = FakeComplete(json.dumps(payload, ensure_ascii=False))
        narration = asyncio.run(
            ModelItineraryNarrator(complete).narrate(make_itinerary())
        )
        assert [s.heritage_id for s in narration.stops] == ["heritage-1"]
        assert [d.day_index for d in narration.days] == [2]

    def test_empty_narration_returns_none(self):
        payload = _narration_payload(
            overview="", days=[], stops=[], unverified=[],
        )
        complete = FakeComplete(json.dumps(payload))
        narration = asyncio.run(
            ModelItineraryNarrator(complete).narrate(make_itinerary())
        )
        assert narration is None

    def test_non_json_output_returns_none(self):
        complete = FakeComplete("第一天的安排如下……")
        narration = asyncio.run(
            ModelItineraryNarrator(complete).narrate(make_itinerary())
        )
        assert narration is None

    def test_model_failure_returns_none(self):
        complete = FakeComplete(error=RuntimeError("超时"))
        narration = asyncio.run(
            ModelItineraryNarrator(complete).narrate(make_itinerary())
        )
        assert narration is None

    def test_long_fields_clipped(self):
        payload = _narration_payload(overview="长" * 5000)
        payload["stops"] = [{
            "heritage_id": "heritage-1",
            "highlight": "看" * 5000, "tip": "提" * 5000,
        }]
        complete = FakeComplete(json.dumps(payload, ensure_ascii=False))
        narration = asyncio.run(
            ModelItineraryNarrator(complete).narrate(make_itinerary())
        )
        assert len(narration.overview) <= 1201  # 截断上限 + 省略号
        assert len(narration.stops[0].highlight) <= 601
        assert len(narration.stops[0].tip) <= 601


class TestSkeletonRendering:

    def test_legs_and_weather_and_pending_rendered(self):
        """路线段/天气/待确认项进入骨架（模型如实复述，不粉饰）。"""
        from Agent.domain.itinerary.travel_planning import (
            InformationStatus,
            ItineraryLeg,
            ItineraryPendingItem,
            WeatherWindow,
        )
        base = make_itinerary()
        from dataclasses import replace as dc_replace
        itinerary = dc_replace(
            base,
            legs=(ItineraryLeg(
                from_location=base.origin,
                to_location=base.days[0].stops[0].location,
                transport_mode="self_driving", distance_km=312.5,
                duration_minutes=240,
                information_status=InformationStatus.ESTIMATED,
            ),),
            weather=(WeatherWindow(
                date_start="2026-10-01", date_end="2026-10-01",
                summary="晴", information_status=InformationStatus.ESTIMATED,
                location_name="延安市", admin_region="陕西省延安市",
            ),),
            pending_items=(ItineraryPendingItem(
                kind="provider_unavailable", reason="某段行车时长暂缺",
            ),),
        )
        complete = FakeComplete(json.dumps(_narration_payload()))
        asyncio.run(ModelItineraryNarrator(complete).narrate(itinerary))
        prompt = complete.prompts[0]
        assert "312.5 公里 / 240 分钟" in prompt
        assert "延安市 2026-10-01 至 2026-10-01：晴" in prompt
        assert "某段行车时长暂缺" in prompt

    def test_leg_without_data_is_explicit(self):
        from Agent.domain.itinerary.travel_planning import (
            InformationStatus,
            ItineraryLeg,
        )
        base = make_itinerary()
        from dataclasses import replace as dc_replace
        itinerary = dc_replace(
            base,
            legs=(ItineraryLeg(
                from_location=base.origin,
                to_location=base.days[0].stops[0].location,
                transport_mode="self_driving", distance_km=None,
                duration_minutes=None,
                information_status=InformationStatus.UNAVAILABLE,
            ),),
        )
        complete = FakeComplete(json.dumps(_narration_payload()))
        asyncio.run(ModelItineraryNarrator(complete).narrate(itinerary))
        assert "距离与时长暂无数据" in complete.prompts[0]
