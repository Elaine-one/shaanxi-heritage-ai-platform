# -*- coding: utf-8 -*-
"""模型辅助 adapter 契约测试——ModelTextCompleter / ModelItineraryNarrator。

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

from Agent.domain.itinerary.travel_planning import LocationPrecision, LocationRef, LocationSource
from Agent.runtime.presentation.text_completer import ModelStreamTextCompleter, ModelTextCompleter
from Agent.runtime.model_provider import ModelCallResult
from Agent.tests.contract._travel_planning_fakes import make_location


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




