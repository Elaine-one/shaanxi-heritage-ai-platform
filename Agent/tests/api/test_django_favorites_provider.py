# -*- coding: utf-8 -*-
"""``DjangoFavoritesProvider`` 转发与响应映射测试。

以 httpx ``MockTransport`` 模拟 Django 收藏 allow-list bridge
（``/api/agent-auth/favorites/``），验证生产 provider 行为契约：

- 转发白名单：只转发 ``Cookie``/``X-CSRFToken``/``Origin``/``Referer``
 四头（与身份 provider 同规则）；绝不转发 ``Authorization``/
 ``X-Actor-User-Id`` 或其他任何头；
- allow-list 收窄（``HeritagePreferenceProvider`` 协议）：仅接受白名单
 字段；``image`` → ``image_ref``；畸形行（缺 name/非法 heritage ID/
 非对象行）→ 上游不可用（fail-closed，不静默转成畸形条目）；
- 响应映射：200 且结构合法 → 快照（int ``user_id`` 归一化 str）；
 401 → ``UNAUTHENTICATED``；403 → ``CSRF_FAILURE``；其他状态/连接失败/
 畸形 200 → ``AUTH_PROVIDER_UNAVAILABLE``（retryable）；
- ``load_user_favorites`` 交叉断言：bridge ``user_id`` 与 actor 不符/
 缺失 → 不可用；空收藏为正常结果；
- ``rebuild_preference_snapshot``：manual 提交序 + rest heritage_id 升序；
- ``PlanningAwareContextAssembler``：无草稿不注入；有草稿在头部插入
 ``system_instruction`` section（provenance ``planning_draft``）并累计
 token；provider 异常按组装失败 fail-closed 上抛。

不连接真实 Django/数据库。Django 侧真实行为由 backend Django 测试覆盖。
"""

import asyncio

import httpx
import pytest

from Agent.api_v1.favorites import (
    DjangoFavoritesProvider,
    UserFavoritesSnapshot,
    load_user_favorites,
)
from Agent.context.planning_aware import PlanningAwareContextAssembler
from Agent.core.contracts import ContextRequest, ContextSource, ErrorCode
from Agent.core.contracts.context import AssemblyBudget, ContextOutput
from Agent.domain.planning_draft.planning import UserFavoriteEntry, rebuild_preference_snapshot
from Agent.runtime import HarnessRuntimeError
from Agent.runtime.models.token_estimation import estimate_text_tokens

FAVORITES_URL = "http://django.test/api/agent-auth/favorites/"

_VALID_ROW = {
    "heritage_id": "heritage-1", "name": "陕西皮影戏",
    "category": "传统戏剧", "region": "陕西", "image": "/media/1.jpg",
    "is_public": True,
}


def _provider(handler) -> DjangoFavoritesProvider:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return DjangoFavoritesProvider(FAVORITES_URL, client)


def _request(headers: dict[str, str] | None = None):
    return httpx.Request("GET", "http://agent.test/api/v1/planning/bootstrap",
                         headers=headers or {})


def _get(provider, request):
    return asyncio.run(provider.get_user_favorites(request))


def _ok_handler(payload):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)
    return handler


class TestHeaderForwarding:
    def test_whitelist_forwarded(self):
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured.update(request.headers)
            return httpx.Response(200, json={
                "user_id": "42", "favorites": [_VALID_ROW],
            })

        _get(_provider(handler), _request({
            "cookie": "sessionid=abc", "x-csrftoken": "tok",
            "origin": "http://localhost:5173", "referer": "https://t/plan",
            "authorization": "Bearer secret", "x-actor-user-id": "999",
            "user-agent": "test",
        }))
        assert captured.get("cookie") == "sessionid=abc"
        assert captured.get("x-csrftoken") == "tok"
        assert captured.get("origin") == "http://localhost:5173"
        assert captured.get("referer") == "https://t/plan"
        # 白名单之外的身份/凭据/内部头一律丢弃（httpx 默认头不算转发）。
        assert "authorization" not in captured
        assert "x-actor-user-id" not in captured

    def test_missing_optional_headers_ok(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"user_id": "42", "favorites": []})

        snapshot = _get(_provider(handler), _request({}))
        assert snapshot.user_id == "42"
        assert snapshot.entries == ()


class TestResponseMapping:
    def test_valid_payload_narrowed_to_allow_list(self):
        snapshot = _get(_provider(_ok_handler({
            "user_id": 42, "favorites": [_VALID_ROW],
        })), _request())
        assert snapshot.user_id == "42"  # int 归一化 str
        (entry,) = snapshot.entries
        assert isinstance(entry, UserFavoriteEntry)
        assert entry.heritage_id == "heritage-1"
        assert entry.name == "陕西皮影戏"
        assert entry.image_ref == "/media/1.jpg"  # bridge ``image`` 投影
        assert entry.is_public is True

    def test_missing_optional_row_fields_defaulted(self):
        snapshot = _get(_provider(_ok_handler({
            "user_id": "42",
            "favorites": [{"heritage_id": "heritage-3", "name": "泥塑"}],
        })), _request())
        entry = snapshot.entries[0]
        assert entry.category == "" and entry.region == ""
        assert entry.image_ref is None and entry.is_public is False

    def test_401_maps_unauthenticated(self):
        def handler(request):
            return httpx.Response(401, json={"error": "unauthenticated"})

        with pytest.raises(HarnessRuntimeError) as exc_info:
            _get(_provider(handler), _request())
        assert exc_info.value.code is ErrorCode.UNAUTHENTICATED
        assert not exc_info.value.retryable

    def test_403_maps_csrf_failure(self):
        def handler(request):
            return httpx.Response(403, json={"error": "csrf_failure"})

        with pytest.raises(HarnessRuntimeError) as exc_info:
            _get(_provider(handler), _request())
        assert exc_info.value.code is ErrorCode.CSRF_FAILURE

    @pytest.mark.parametrize("status", [500, 502, 404, 302])
    def test_unexpected_status_maps_unavailable(self, status):
        def handler(request):
            return httpx.Response(status, json={})

        with pytest.raises(HarnessRuntimeError) as exc_info:
            _get(_provider(handler), _request())
        assert exc_info.value.code is ErrorCode.AUTH_PROVIDER_UNAVAILABLE
        assert exc_info.value.retryable

    def test_connection_error_maps_unavailable(self):
        def handler(request):
            raise httpx.ConnectError("refused")

        with pytest.raises(HarnessRuntimeError) as exc_info:
            _get(_provider(handler), _request())
        assert exc_info.value.code is ErrorCode.AUTH_PROVIDER_UNAVAILABLE
        assert exc_info.value.retryable

    @pytest.mark.parametrize("payload", [
        {},                                    # 缺 user_id/favorites
        {"user_id": "42"},                     # 缺 favorites
        {"user_id": "42", "favorites": "x"},   # favorites 非列表
        {"user_id": True, "favorites": []},    # bool user_id 拒绝
        {"user_id": None, "favorites": []},    # user_id 缺失值
        {"user_id": "42", "favorites": [{"heritage_id": "heritage-1"}]},   # 缺 name
        {"user_id": "42", "favorites": [{"name": "皮影"}]},                # 缺 heritage_id
        {"user_id": "42", "favorites": [{"heritage_id": "heritage-0", "name": "x"}]},
        {"user_id": "42", "favorites": ["not-an-object"]},
    ])
    def test_malformed_payloads_fail_closed(self, payload):
        with pytest.raises(HarnessRuntimeError) as exc_info:
            _get(_provider(_ok_handler(payload)), _request())
        assert exc_info.value.code is ErrorCode.AUTH_PROVIDER_UNAVAILABLE
        assert exc_info.value.retryable

    def test_non_json_200_fail_closed(self):
        def handler(request):
            return httpx.Response(200, content=b"<html>oops</html>")

        with pytest.raises(HarnessRuntimeError) as exc_info:
            _get(_provider(handler), _request())
        assert exc_info.value.code is ErrorCode.AUTH_PROVIDER_UNAVAILABLE

    def test_invalid_url_rejected_eagerly(self):
        with pytest.raises(ValueError):
            DjangoFavoritesProvider("/api/agent-auth/favorites/",
                                    httpx.AsyncClient())


class TestLoadUserFavorites:
    def test_matching_user_returns_entries(self):
        snapshot = UserFavoritesSnapshot(
            user_id="42", entries=(UserFavoriteEntry(
                heritage_id="heritage-1", name="皮影", category="", region="",
                image_ref=None, is_public=True,
            ),),
        )
        entries = load_user_favorites(snapshot, "42")
        assert [e.heritage_id for e in entries] == ["heritage-1"]

    def test_mismatched_user_fail_closed(self):
        snapshot = UserFavoritesSnapshot(user_id="43", entries=())
        with pytest.raises(HarnessRuntimeError) as exc_info:
            load_user_favorites(snapshot, "42")
        assert exc_info.value.code is ErrorCode.AUTH_PROVIDER_UNAVAILABLE

    def test_none_user_fail_closed(self):
        snapshot = UserFavoritesSnapshot(user_id=None, entries=())
        with pytest.raises(HarnessRuntimeError):
            load_user_favorites(snapshot, "42")

    def test_empty_favorites_is_normal(self):
        assert load_user_favorites(
            UserFavoritesSnapshot(user_id="42", entries=()), "42"
        ) == ()


class TestRebuildPreferenceSnapshot:
    def _favorites(self):
        return (
            UserFavoriteEntry(heritage_id="heritage-2", name="泥塑",
                              category="", region="", image_ref=None,
                              is_public=True),
            UserFavoriteEntry(heritage_id="heritage-1", name="皮影",
                              category="", region="", image_ref=None,
                              is_public=True),
        )

    def test_manual_order_and_rest_sorted(self):
        manual, rest = rebuild_preference_snapshot(
            self._favorites(), ["heritage-2"]
        )
        assert [e.heritage_id for e in manual] == ["heritage-2"]
        assert [e.heritage_id for e in rest] == ["heritage-1"]  # 升序

    def test_forged_selection_rejected(self):
        with pytest.raises(HarnessRuntimeError):
            rebuild_preference_snapshot(self._favorites(), ["heritage-999"])


class _FakeInnerAssembler:
    def __init__(self, sections=(), total_tokens=7):
        self._sections = list(sections)
        self._total_tokens = total_tokens
        self.calls = []

    def assemble(self, request):
        self.calls.append(request)
        return ContextOutput(
            thread_id=request.thread_id,
            sections=self._sections, total_tokens=self._total_tokens,
        )


class TestPlanningAwareContextAssembler:
    _THREAD_ID = "11111111-1111-1111-1111-111111111111"

    def _request(self, thread_id=None, actor="u1"):
        return ContextRequest(
            thread_id=thread_id or self._THREAD_ID, actor_user_id=actor,
            user_input="你好",
            budget=AssemblyBudget(total_tokens=8000, per_source_tokens={}),
        )

    def test_no_guidance_passthrough(self):
        inner = _FakeInnerAssembler()
        assembler = PlanningAwareContextAssembler(inner, lambda t, a: None)
        output = assembler.assemble(self._request())
        assert output.total_tokens == 7
        # ContextOutput 冻结后 sections 是 tuple：None 引导不产生空 section。
        assert list(output.sections) == []
        assert len(inner.calls) == 1

    def test_guidance_inserted_at_head_with_provenance(self):
        inner = _FakeInnerAssembler(
            sections=[{"source": ContextSource.USER_INPUT, "text": "你好"}],
            total_tokens=7,
        )
        assembler = PlanningAwareContextAssembler(
            inner, lambda t, a: f"引导文本-{t}-{a}",
        )
        thread_id, actor = self._THREAD_ID, "u42"
        output = assembler.assemble(self._request(thread_id, actor))
        guidance = f"引导文本-{thread_id}-{actor}"
        assert output.sections[0]["source"] is ContextSource.SYSTEM_INSTRUCTION
        assert output.sections[0]["text"] == guidance
        assert output.sections[0]["provenance"] == {"planning_draft": True}
        assert output.sections[1] == {
            "source": ContextSource.USER_INPUT, "text": "你好",
        }
        # token 计入引导文本的统一估算值。
        assert output.total_tokens == 7 + estimate_text_tokens(guidance)

    def test_empty_guidance_not_injected(self):
        inner = _FakeInnerAssembler()
        assembler = PlanningAwareContextAssembler(inner, lambda t, a: "")
        output = assembler.assemble(self._request())
        assert list(output.sections) == []

    def test_provider_exception_propagates_fail_closed(self):
        def provider(thread_id, actor):
            raise RuntimeError("draft store unavailable")

        assembler = PlanningAwareContextAssembler(_FakeInnerAssembler(), provider)
        with pytest.raises(RuntimeError):
            assembler.assemble(self._request())
