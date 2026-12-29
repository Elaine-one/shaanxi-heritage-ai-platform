"""Opt-in real-model behavior probe with synthetic weather, no user data or DB.

HERITAGE_LIVE_ADVISOR_SMOKE=1 enables bounded calls through the existing LLM_*
configuration. This is not a real weather-provider or full itinerary E2E test.
"""
import asyncio
import os
from datetime import timedelta

# 北京日历日口径（core.contracts.clock）：断言不得用本地 date.today()——
# CI 为 UTC，UTC 16-24 点期间二者相差一天会假红。
from Agent.core.contracts.clock import beijing_today
from types import SimpleNamespace

import pytest

from Agent.bootstrap.dev_server import load_local_dev_environment
from Agent.tools.travel_read_tools import build_travel_read_tools
from Agent.core.contracts import ContextOutput, load_runtime_limits
from Agent.domain.itinerary.travel_planning import (
    CapabilityState, CapabilityStatus, InformationStatus, LocationPrecision,
    LocationRef, LocationResolution, LocationSource, WeatherSnapshot, WeatherWindow,
)
from Agent.prompts.travel_assistant_v1 import (
    travel_assistant_core_instruction,
    travel_assistant_date_reminder,
)
from Agent.runtime.models.model import ModelRequest
from Agent.runtime.model_provider import build_canonical_production_model
from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
from Agent.runtime.tooling.tools import ToolExecutor


@pytest.fixture(autouse=True)
def mock_env():
    """Live probe uses actual LLM_*; shadow the parent fixture's fake model/provider.

 No dotenv or process settings are written. The probe remains opt-in.
 """
    yield


@pytest.mark.skipif(os.environ.get("HERITAGE_LIVE_ADVISOR_SMOKE") != "1",
                    reason="real model calls are opt-in")
def test_real_model_uses_weather_and_adapts_advice_without_draft():
    async def probe():
        queries = []
        location = LocationRef(raw_text="西安", name="西安市", longitude="108.94",
            latitude="34.34", precision=LocationPrecision.EXACT, source=LocationSource.PROVIDER)
        capability = CapabilityStatus(state=CapabilityState.AVAILABLE, provider="test_weather")
        async def resolve(place):
            return LocationResolution(capability=capability, location=location)
        async def weather(point, start, end):
            queries.append((point, start, end))
            return WeatherSnapshot(capability=capability, windows=(WeatherWindow(
                date_start=start, date_end=end, summary="预计有雨，户外路面湿滑",
                information_status=InformationStatus.ESTIMATED, location_name=point.name),))
        bundle = build_travel_read_tools(SimpleNamespace(
            geocoding=SimpleNamespace(resolve_location=resolve),
            weather=SimpleNamespace(get_weather_window=weather)))
        # Only weather is relevant to this ordinary consultation, no draft tools.
        tool = next(t for t in bundle.tools if t.descriptor.name == "lookup_travel_weather")
        executor = ToolExecutor([tool], default_timeout_seconds=10)
        env = load_local_dev_environment()
        model = build_canonical_production_model(env, limits=load_runtime_limits(env),
            tool_catalog=StaticToolCatalog([tool.descriptor]))
        instruction = (travel_assistant_core_instruction()
                       + "\n" + travel_assistant_date_reminder())
        context = ContextOutput(thread_id="advisor-smoke", total_tokens=len(instruction),
            sections=[{"source": "system_instruction", "text": instruction}])
        request = ModelRequest(run_id="advisor-smoke", thread_id="advisor-smoke", context=context,
            actor_user_id="synthetic", user_input="西安明天会下雨吗？本来想户外散步，帮我看看怎么安排比较合适。",
            allowed_tools=(tool.descriptor.name,), remaining_wall_clock_seconds=90)
        try:
            response = await model.step(request)
            assert any(c.name == tool.descriptor.name for c in response.tool_calls)
            results = [await executor.execute_one(c) for c in response.tool_calls]
            assert all(r.ok for r in results)
            request = ModelRequest(run_id=request.run_id, thread_id=request.thread_id, context=context,
                actor_user_id="synthetic", user_input=request.user_input,
                allowed_tools=(), remaining_wall_clock_seconds=90,
                prior_tool_calls=tuple(response.tool_calls), pending_tool_results=results)
            answer = await model.step(request)
            assert "雨" in answer.content
            assert any(word in answer.content for word in ("室内", "避雨", "休息", "调整时段", "改时间"))
            assert queries[0][0].name == "西安市"
            assert queries[0][1] == (beijing_today() + timedelta(days=1)).isoformat()
        finally:
            await model.aclose()
    asyncio.run(asyncio.wait_for(probe(), timeout=180))
