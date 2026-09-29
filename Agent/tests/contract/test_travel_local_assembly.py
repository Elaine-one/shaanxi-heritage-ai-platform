# -*- coding: utf-8 -*-
"""本机旅行能力装配契约测试（B07-C36）。

该装配入口此前**零测试覆盖**；本批改动（MCP 增量能力 + 会话生命周期）全部
落在这里，故一并补上。

覆盖：

- **纯增量语义**：MCP 与 REST 并存，不是二选一——装了 MCP 不得顶掉地点
  解析/路线/天气；
- **未配置即缺席**：没给 MCP 地址时 ``distance``/``poi`` 为 ``None``（"未装
  配"是正常状态，不是异常）；
- **装配期不建会话**：启动不依赖外部服务可达（这是有意的设计，不是遗漏）；
- **会话生命周期**：一条会话供两个 adapter 共用、只登记一次、由能力包的
  ``aclose()`` 收口；
- fail-closed：缺高德凭据、缺 heritage_db 只读凭据一律拒绝装配，错误消息
  只报**键名**不回显值。

全部离线：三个 MySQL 事实源与高德 adapter 都是惰性构造（构造期零连接、
零网络），``env`` 显式注入故不读任何 dotenv 文件。
"""

import asyncio

import pytest

from Agent.infrastructure.travel.amap_mcp_adapter import (
    AmapMcpDistanceAdapter,
    AmapMcpPoiAdapter,
)
from Agent.infrastructure.travel.config import TravelProviderConfigError
from Agent.infrastructure.travel.local_assembly import (
    LocalTravelProviderBundle,
    TravelAssemblyError,
    build_local_travel_providers,
)

_FAKE_KEY = "fake-amap-key-for-tests"
_MCP_ENDPOINT = "https://mcp.amap.com/mcp"


def _env(**overrides) -> dict:
    """装配所需的最小 env（占位值；不含任何真实凭据）。"""
    env = {
        "AMAP_API_KEY": _FAKE_KEY,
        "HERITAGE_CORPUS_RO_DB_HOST": "127.0.0.1",
        "HERITAGE_CORPUS_RO_DB_PORT": "3306",
        "HERITAGE_CORPUS_RO_DB_NAME": "heritage_db",
        "HERITAGE_CORPUS_RO_DB_USER": "ro_user",
        "HERITAGE_CORPUS_RO_DB_PASSWORD": "test-placeholder",
    }
    env.update(overrides)
    return env


def _bundle(**overrides) -> LocalTravelProviderBundle:
    return build_local_travel_providers(env=_env(**overrides))


# ── 纯增量：装了什么、没顶掉什么 ─────────────────────────────────────────

class TestAdditiveAssembly:

    def test_without_mcp_endpoint_capabilities_are_absent(self):
        bundle = _bundle()
        assert bundle.distance is None
        assert bundle.poi is None

    def test_with_mcp_endpoint_both_capabilities_appear(self):
        bundle = _bundle(HERITAGE_TRAVEL_MCP_ENDPOINT=_MCP_ENDPOINT)
        assert isinstance(bundle.distance, AmapMcpDistanceAdapter)
        assert isinstance(bundle.poi, AmapMcpPoiAdapter)

    def test_mcp_does_not_displace_rest_capabilities(self):
        """按能力混合：装了 MCP，REST 那几项照旧在。"""
        bundle = _bundle(HERITAGE_TRAVEL_MCP_ENDPOINT=_MCP_ENDPOINT)
        assert bundle.planner is not None
        assert bundle.geocoding is not None

    def test_planner_is_present_regardless(self):
        for overrides in ({}, {"HERITAGE_TRAVEL_MCP_ENDPOINT": _MCP_ENDPOINT}):
            assert _bundle(**overrides).planner is not None

    def test_transport_choice_reaches_provenance(self):
        bundle = _bundle(
            HERITAGE_TRAVEL_MCP_ENDPOINT=_MCP_ENDPOINT,
            HERITAGE_TRAVEL_MCP_TRANSPORT="sse",
        )
        assert bundle.distance.provider_name == "amap_mcp_sse"
        assert bundle.poi.provider_name == "amap_mcp_sse"


# ── 会话生命周期 ─────────────────────────────────────────────────────────

class TestSessionLifecycle:

    def test_adapters_share_one_session_owner(self):
        """一条会话供两个 adapter 共用：各建一个会白白多一条连接。"""
        bundle = _bundle(HERITAGE_TRAVEL_MCP_ENDPOINT=_MCP_ENDPOINT)
        assert bundle.distance._client is bundle.poi._client

    def test_session_owner_is_registered_for_close_exactly_once(self):
        """登记两次会让关闭路径重复关闭同一条会话。"""
        bundle = _bundle(HERITAGE_TRAVEL_MCP_ENDPOINT=_MCP_ENDPOINT)
        client = bundle.distance._client
        assert list(bundle._closables).count(client) == 1

    def test_adapters_are_not_registered_for_close(self):
        """adapter 只是使用者，会话归客户端所有——登记 adapter 会关到空处。"""
        bundle = _bundle(HERITAGE_TRAVEL_MCP_ENDPOINT=_MCP_ENDPOINT)
        assert bundle.distance not in bundle._closables
        assert bundle.poi not in bundle._closables

    def test_assembly_opens_no_session(self):
        """装配是同步函数、不握手：启动不依赖外部服务可达。

        这也是"启动即 fail-closed 验证连通性"做不到的原因——真要做就得把
        装配改成异步，代价大于收益；失败留到首次调用按能力失败呈现，效果
        相同（没有可回退的第二实现）。
        """
        bundle = _bundle(HERITAGE_TRAVEL_MCP_ENDPOINT=_MCP_ENDPOINT)
        assert bundle.distance._client.is_open is False

    def test_aclose_reaches_the_session_owner(self):
        bundle = _bundle(HERITAGE_TRAVEL_MCP_ENDPOINT=_MCP_ENDPOINT)
        client = bundle.distance._client
        calls: list[int] = []

        async def _spy() -> None:
            calls.append(1)

        client.aclose = _spy
        asyncio.run(bundle.aclose())
        assert calls == [1]

    def test_aclose_without_mcp_is_a_noop(self):
        bundle = _bundle()
        asyncio.run(bundle.aclose())
        asyncio.run(bundle.aclose())  # 幂等

    def test_aclose_is_idempotent_with_mcp(self):
        bundle = _bundle(HERITAGE_TRAVEL_MCP_ENDPOINT=_MCP_ENDPOINT)
        asyncio.run(bundle.aclose())
        asyncio.run(bundle.aclose())


# ── fail-closed ─────────────────────────────────────────────────────────

class TestAssemblyFailClosed:

    def test_missing_amap_key_rejected(self):
        env = _env()
        env.pop("AMAP_API_KEY")
        with pytest.raises(TravelAssemblyError, match="高德地图服务未配置"):
            build_local_travel_providers(env=env)

    @pytest.mark.parametrize("missing", [
        "HERITAGE_CORPUS_RO_DB_HOST",
        "HERITAGE_CORPUS_RO_DB_PORT",
        "HERITAGE_CORPUS_RO_DB_NAME",
        "HERITAGE_CORPUS_RO_DB_USER",
        "HERITAGE_CORPUS_RO_DB_PASSWORD",
    ])
    def test_missing_ro_db_key_rejected_by_name(self, missing):
        env = _env()
        env.pop(missing)
        with pytest.raises(TravelAssemblyError) as excinfo:
            build_local_travel_providers(env=env)
        # 报键名足以定位，且不泄露任何值。
        assert missing in str(excinfo.value)

    def test_non_numeric_ro_db_port_rejected(self):
        with pytest.raises(TravelAssemblyError, match="不是合法端口"):
            _bundle(HERITAGE_CORPUS_RO_DB_PORT="not-a-port")

    def test_error_messages_never_echo_the_credential(self):
        with pytest.raises(TravelAssemblyError) as excinfo:
            _bundle(HERITAGE_CORPUS_RO_DB_PORT="not-a-port")
        assert _FAKE_KEY not in str(excinfo.value)

    def test_mcp_endpoint_without_credential_rejected_at_config_layer(self):
        """MCP 与 REST 共用凭据：没有凭据就谈不上装配（配置层拒，不静默跳过）。"""
        env = _env(HERITAGE_TRAVEL_MCP_ENDPOINT=_MCP_ENDPOINT)
        env.pop("AMAP_API_KEY")
        with pytest.raises(TravelProviderConfigError, match="配置不完整"):
            build_local_travel_providers(env=env)
