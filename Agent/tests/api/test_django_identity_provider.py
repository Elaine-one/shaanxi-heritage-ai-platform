# -*- coding: utf-8 -*-
"""``DjangoSessionIdentityProvider`` 转发与响应映射测试（；安全修正后契约）。

以 httpx ``MockTransport`` 模拟 Django 内部验证 endpoint
（``/api/agent-auth/verify/``），验证生产 provider 的行为契约：

- 认证顺序（安全修正后）：所有请求先以 **GET** 验证 session；session 无效
 （401）→ 直接终止，**不再发起 CSRF 调用**；session 有效且方法 unsafe →
 再以 **POST** 执行 Django 真实 CSRF 校验；safe 方法仅一次 GET；
- 转发白名单：只转发 ``Cookie``/``X-CSRFToken``/``Origin``/``Referer``
 四个头（Origin/Referer 供 Django CSRF 来源校验——修正前这两个头被丢弃，
 反例在本类锁定）；绝不转发 ``X-Actor-User-Id``/``Authorization``/Host/
 其他任何自声明身份或"内部可信"头；
- 响应映射（两段一致）：200+``user_id`` → ``ActorIdentity``（int 归一化
 为 str）；401 → ``UNAUTHENTICATED``；403 → ``CSRF_FAILURE``；其他状态/
 连接失败/超时/畸形 200 → ``AUTH_PROVIDER_UNAVAILABLE``（retryable）。

不连接真实 Django/Redis/数据库。Django 侧真实 Session/CSRF/Origin 行为由
backend Django 测试（``heritage_api.tests``）覆盖。
"""

import asyncio

import httpx
import pytest

from Agent.api_v1.auth import DjangoSessionIdentityProvider
from Agent.core.contracts import ErrorCode
from Agent.runtime import HarnessRuntimeError

VERIFY_URL = "http://django.test/api/agent-auth/verify/"


def _provider(handler) -> DjangoSessionIdentityProvider:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return DjangoSessionIdentityProvider(verify_url=VERIFY_URL, client=client)


def _request(method: str, headers: dict[str, str] | None = None):
    return httpx.Request(method, "http://agent.test/api/v1/threads",
                         headers=headers or {})


def _resolve(provider, request):
    return asyncio.run(provider.resolve(request))


def _method_handler(responses: dict[str, httpx.Response]):
    """按被调用的 HTTP 方法返回预设响应（模拟两段调用链路）。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return responses[request.method]
    return handler


class TestCallSequence:
    """认证顺序：session 判定一律先于 CSRF；session 失败短路 CSRF 调用。"""

    def test_safe_method_calls_get_once(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.method)
            return httpx.Response(200, json={"user_id": "42"})

        identity = _resolve(
            _provider(handler),
            _request("GET", {"cookie": "sessionid=abc"}),
        )
        assert calls == ["GET"]
        assert identity.user_id == "42"

    def test_username_payload_maps_to_display_name_and_is_optional(self):
        """可选 username → display_name（缺省/畸形回退空串，不影响身份）。"""
        def named(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"user_id": "42", "username": "张三"})

        identity = _resolve(
            _provider(named), _request("GET", {"cookie": "sessionid=abc"}))
        assert (identity.user_id, identity.display_name) == ("42", "张三")

        def unnamed(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"user_id": "42"})

        identity = _resolve(
            _provider(unnamed), _request("GET", {"cookie": "sessionid=abc"}))
        assert (identity.user_id, identity.display_name) == ("42", "")

        def malformed(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"user_id": "42", "username": 7})

        identity = _resolve(
            _provider(malformed), _request("GET", {"cookie": "sessionid=abc"}))
        assert (identity.user_id, identity.display_name) == ("42", "")

    def test_unsafe_method_calls_get_then_post(self):
        """unsafe：先 GET 验证 session，有效后才 POST 做 CSRF 校验。"""
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.method)
            return httpx.Response(200, json={"user_id": "42"})

        identity = _resolve(
            _provider(handler),
            _request("POST", {"cookie": "sessionid=abc", "x-csrftoken": "tok"}),
        )
        assert calls == ["GET", "POST"]
        assert identity.user_id == "42"

    @pytest.mark.parametrize("method", ["PUT", "PATCH", "DELETE"])
    def test_other_unsafe_methods_call_get_then_post(self, method):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.method)
            return httpx.Response(200, json={"user_id": "1"})

        _resolve(_provider(handler), _request(method, {"cookie": "sid=1"}))
        assert calls == ["GET", "POST"]

    def test_session_failure_short_circuits_csrf_call(self):
        """session 无效（GET 401）→ 直接 UNAUTHENTICATED，不发起 CSRF 调用。

 安全修正反例：修正前 unsafe 请求单次直接 POST Django，CSRF 中间件
 先行拒绝 → "无 session + 无 CSRF" 得到 403；修正后 session 判定
 先行且失败即短路。"""
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.method)
            return httpx.Response(401, json={"error": "unauthenticated"})

        with pytest.raises(HarnessRuntimeError) as exc_info:
            _resolve(
                _provider(handler),
                _request("POST", {"x-csrftoken": "tok"}),  # 无 cookie
            )
        assert calls == ["GET"], "session 失败后不得再发起 CSRF POST"
        assert exc_info.value.code is ErrorCode.UNAUTHENTICATED
        assert not exc_info.value.retryable


class TestHeaderForwarding:
    """转发白名单：四头可转发；身份伪造/内部可信头绝不转发。"""

    def test_whitelisted_headers_forwarded_on_both_calls(self):
        """Cookie/X-CSRFToken/Origin/Referer 在两段调用中都被转发。

 安全修正反例：修正前 Origin/Referer 被丢弃，Django 无法对内部
 http hop 执行浏览器来源校验。"""
        captured = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append({k: request.headers.get(k)
                             for k in ("cookie", "x-csrftoken",
                                       "origin", "referer")})
            return httpx.Response(200, json={"user_id": "1"})

        incoming = {
            "cookie": "sessionid=abc",
            "x-csrftoken": "tok",
            "origin": "http://localhost:5173",
            "referer": "http://localhost:5173/plan",
        }
        _resolve(_provider(handler), _request("POST", incoming))
        assert len(captured) == 2  # GET + POST 两段
        for forwarded in captured:
            assert forwarded == {
                "cookie": "sessionid=abc",
                "x-csrftoken": "tok",
                "origin": "http://localhost:5173",
                "referer": "http://localhost:5173/plan",
            }

    def test_missing_headers_not_injected(self):
        """请求未携带的头不得凭空注入（存在才转发）。"""
        captured = []

        def handler(request: httpx.Request) -> httpx.Response:
            captured.append({k.lower() for k in request.headers.keys()})
            return httpx.Response(200, json={"user_id": "1"})

        _resolve(_provider(handler), _request("GET"))
        assert "cookie" not in captured[0]
        assert "x-csrftoken" not in captured[0]
        assert "origin" not in captured[0]
        assert "referer" not in captured[0]

    def test_identity_and_trust_headers_not_forwarded(self):
        """``X-Actor-User-Id``/Authorization/内部可信头/任意其他头一律不转发。"""
        captured = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["headers"] = {k.lower() for k in request.headers.keys()}
            captured["user_agent"] = request.headers.get("user-agent", "")
            return httpx.Response(200, json={"user_id": "1"})

        incoming = {
            "cookie": "sessionid=abc",
            "x-csrftoken": "tok",
            "origin": "http://localhost:5173",
            "referer": "http://localhost:5173/plan",
            "x-actor-user-id": "owner",
            "x-internal-trust": "yes",
            "authorization": "Bearer stolen",
            "user-agent": "pytest",
        }
        _resolve(_provider(handler), _request("POST", incoming))
        forwarded = captured["headers"]
        # 白名单四头照常转发；httpx 传输层自动附加的 host/accept/user-agent
        # 等默认头不属于"转发"，不在此约束内
        assert {"cookie", "x-csrftoken", "origin", "referer"} <= forwarded
        assert not forwarded & {
            "x-actor-user-id", "x-internal-trust", "authorization",
        }
        # 请求原有的 user-agent 值未被透传（转发出去的是 httpx 自身默认值）
        assert "pytest" not in captured["user_agent"]

    def test_int_user_id_normalized_to_str(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"user_id": 42})

        identity = _resolve(_provider(handler), _request("GET"))
        assert identity.user_id == "42"


class TestResponseMapping:
    def test_get_401_maps_to_unauthenticated(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": "unauthenticated"})

        with pytest.raises(HarnessRuntimeError) as exc_info:
            _resolve(_provider(handler), _request("GET"))
        assert exc_info.value.code is ErrorCode.UNAUTHENTICATED
        assert not exc_info.value.retryable

    def test_post_403_maps_to_csrf_failure(self):
        """GET（session）通过后 POST 被 CSRF 中间件拒绝 → CSRF_FAILURE。"""
        handler = _method_handler({
            "GET": httpx.Response(200, json={"user_id": "1"}),
            "POST": httpx.Response(403, text="Forbidden (CSRF token missing.)"),
        })
        with pytest.raises(HarnessRuntimeError) as exc_info:
            _resolve(_provider(handler),
                     _request("POST", {"cookie": "sid=1", "x-csrftoken": "t"}))
        assert exc_info.value.code is ErrorCode.CSRF_FAILURE
        assert not exc_info.value.retryable

    def test_get_403_maps_to_provider_unavailable(self):
        """session 判定段（GET）出现 403 属意外状态（该段不做 CSRF）→
 UNAVAILABLE，不得误报 CSRF_FAILURE。"""
        handler = _method_handler({
            "GET": httpx.Response(403, text="unexpected 403"),
            "POST": httpx.Response(200, json={"user_id": "1"}),
        })
        with pytest.raises(HarnessRuntimeError) as exc_info:
            _resolve(_provider(handler),
                     _request("POST", {"cookie": "sid=1", "x-csrftoken": "t"}))
        assert exc_info.value.code is ErrorCode.AUTH_PROVIDER_UNAVAILABLE
        assert exc_info.value.retryable

    def test_post_401_maps_to_unauthenticated(self):
        """第二段 POST 返回 401（如两段之间 session 失效）→ UNAUTHENTICATED。"""
        handler = _method_handler({
            "GET": httpx.Response(200, json={"user_id": "1"}),
            "POST": httpx.Response(401, json={"error": "unauthenticated"}),
        })
        with pytest.raises(HarnessRuntimeError) as exc_info:
            _resolve(_provider(handler),
                     _request("POST", {"cookie": "sid=1", "x-csrftoken": "t"}))
        assert exc_info.value.code is ErrorCode.UNAUTHENTICATED

    def test_both_calls_200_returns_identity(self):
        handler = _method_handler({
            "GET": httpx.Response(200, json={"user_id": "7"}),
            "POST": httpx.Response(200, json={"user_id": "7"}),
        })
        identity = _resolve(_provider(handler),
                            _request("POST", {"cookie": "sid=1",
                                              "x-csrftoken": "t"}))
        assert identity.user_id == "7"

    @pytest.mark.parametrize("status_code", [500, 502, 302, 400])
    def test_get_unexpected_status_maps_to_provider_unavailable(self, status_code):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, text="unexpected")

        with pytest.raises(HarnessRuntimeError) as exc_info:
            _resolve(_provider(handler), _request("GET"))
        assert exc_info.value.code is ErrorCode.AUTH_PROVIDER_UNAVAILABLE
        assert exc_info.value.retryable

    @pytest.mark.parametrize("status_code", [500, 400])
    def test_post_unexpected_status_maps_to_provider_unavailable(self, status_code):
        """第二段（CSRF 调用）的意外状态同样映射 UNAVAILABLE。"""
        handler = _method_handler({
            "GET": httpx.Response(200, json={"user_id": "1"}),
            "POST": httpx.Response(status_code, text="unexpected"),
        })
        with pytest.raises(HarnessRuntimeError) as exc_info:
            _resolve(_provider(handler),
                     _request("POST", {"cookie": "sid=1", "x-csrftoken": "t"}))
        assert exc_info.value.code is ErrorCode.AUTH_PROVIDER_UNAVAILABLE
        assert exc_info.value.retryable

    def test_get_timeout_maps_to_provider_unavailable(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("connection timed out", request=request)

        with pytest.raises(HarnessRuntimeError) as exc_info:
            _resolve(_provider(handler), _request("GET"))
        assert exc_info.value.code is ErrorCode.AUTH_PROVIDER_UNAVAILABLE
        assert exc_info.value.retryable

    def test_post_timeout_maps_to_provider_unavailable(self):
        """第二段调用超时同样映射 UNAVAILABLE（不得降级为 401/403）。"""
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json={"user_id": "1"})
            raise httpx.ReadTimeout("read timed out", request=request)

        with pytest.raises(HarnessRuntimeError) as exc_info:
            _resolve(_provider(handler),
                     _request("POST", {"cookie": "sid=1", "x-csrftoken": "t"}))
        assert exc_info.value.code is ErrorCode.AUTH_PROVIDER_UNAVAILABLE
        assert exc_info.value.retryable

    def test_connection_error_maps_to_provider_unavailable(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        with pytest.raises(HarnessRuntimeError) as exc_info:
            _resolve(_provider(handler), _request("GET"))
        assert exc_info.value.code is ErrorCode.AUTH_PROVIDER_UNAVAILABLE

    def test_malformed_json_200_on_get_maps_to_provider_unavailable(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="not-json")

        with pytest.raises(HarnessRuntimeError) as exc_info:
            _resolve(_provider(handler), _request("GET"))
        assert exc_info.value.code is ErrorCode.AUTH_PROVIDER_UNAVAILABLE
        assert exc_info.value.retryable

    def test_malformed_json_200_on_post_maps_to_provider_unavailable(self):
        """第二段 200 但响应畸形（缺 user_id 等）→ UNAVAILABLE。"""
        handler = _method_handler({
            "GET": httpx.Response(200, json={"user_id": "1"}),
            "POST": httpx.Response(200, text="not-json"),
        })
        with pytest.raises(HarnessRuntimeError) as exc_info:
            _resolve(_provider(handler),
                     _request("POST", {"cookie": "sid=1", "x-csrftoken": "t"}))
        assert exc_info.value.code is ErrorCode.AUTH_PROVIDER_UNAVAILABLE

    @pytest.mark.parametrize("payload", [
        {},                       # 缺 user_id
        {"user_id": None},        # 非字符串/整数
        {"user_id": True},        # bool 不得通过
        {"user_id": ["1"]},       # 列表
        {"user_id": {"id": 1}},   # dict
    ])
    def test_invalid_user_id_payload_maps_to_provider_unavailable(self, payload):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=payload)

        with pytest.raises(HarnessRuntimeError) as exc_info:
            _resolve(_provider(handler), _request("GET"))
        assert exc_info.value.code is ErrorCode.AUTH_PROVIDER_UNAVAILABLE


class TestConstructionContract:
    def test_verify_url_must_be_http(self):
        client = httpx.AsyncClient()
        with pytest.raises(ValueError):
            DjangoSessionIdentityProvider(verify_url="ftp://x/verify",
                                          client=client)

    def test_client_must_be_injected(self):
        """client 显式注入（构造期校验，不持有全局连接）。"""
        with pytest.raises(TypeError):
            DjangoSessionIdentityProvider(verify_url=VERIFY_URL)
