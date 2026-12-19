# -*- coding: utf-8 -*-
"""B07-F2 同源 canonical 网关测试。

全部上游调用使用 httpx.MockTransport，不启动 canonical 服务、不连接真实
数据库或旧 Agent。重点是网关边界：显式地址、最小头转发、安全故障和 SSE
非缓冲透传。
"""

from __future__ import annotations

from unittest.mock import patch

import httpx
from django.test import TestCase, override_settings


class CanonicalProxyTests(TestCase):
    def _mock_client(self, handler):
        return httpx.Client(transport=httpx.MockTransport(handler))

    def test_retired_legacy_agent_proxy_is_not_routed(self):
        response = self.client.get("/api/agent/health")

        self.assertEqual(response.status_code, 404)

    @override_settings(CANONICAL_AGENT_SERVICE_URL="")
    def test_missing_service_configuration_fails_closed_without_legacy_fallback(self):
        response = self.client.get("/api/v1/threads/")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.json(),
            {
                "code": "CANONICAL_SERVICE_UNAVAILABLE",
                "message": "新版对话服务暂不可用，请稍后重试",
                "retryable": True,
            },
        )

    @override_settings(CANONICAL_AGENT_SERVICE_URL="https://canonical.test/base")
    def test_path_bearing_service_configuration_fails_closed(self):
        response = self.client.get("/api/v1/threads/")

        self.assertEqual(response.status_code, 503)
        self.assertNotIn("canonical.test", response.content.decode())
        self.assertNotIn("/base", response.content.decode())

    @override_settings(CANONICAL_AGENT_SERVICE_URL="http://canonical.test")
    def test_post_forwards_only_required_browser_and_protocol_headers(self):
        observed = {}

        def handler(request: httpx.Request) -> httpx.Response:
            observed["method"] = request.method
            observed["url"] = str(request.url)
            observed["body"] = request.content
            observed["headers"] = dict(request.headers)
            return httpx.Response(201, json={"thread_id": "ok"})

        with patch(
            "heritage_api.api.canonical_proxy._new_http_client",
            side_effect=lambda **_: self._mock_client(handler),
        ):
            response = self.client.post(
                "/api/v1/threads/?limit=2",
                data='{"title":"规划"}',
                content_type="application/json",
                HTTP_COOKIE="sessionid=session-value; csrftoken=csrf-value",
                HTTP_X_CSRFTOKEN="csrf-value",
                HTTP_ORIGIN="http://testserver",
                HTTP_REFERER="http://testserver/pages/agent-workbench.html",
                HTTP_X_ACTOR_USER_ID="must-be-rejected-downstream",
                HTTP_AUTHORIZATION="Bearer must-not-pass",
                HTTP_X_FORWARDED_FOR="not-a-trust-boundary",
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(observed["method"], "POST")
        self.assertEqual(
            observed["url"], "http://canonical.test/api/v1/threads/?limit=2"
        )
        self.assertEqual(observed["body"], b'{"title":"\xe8\xa7\x84\xe5\x88\x92"}')
        headers = observed["headers"]
        self.assertEqual(headers["cookie"], "sessionid=session-value; csrftoken=csrf-value")
        self.assertEqual(headers["x-csrftoken"], "csrf-value")
        self.assertEqual(headers["origin"], "http://testserver")
        self.assertEqual(headers["referer"], "http://testserver/pages/agent-workbench.html")
        # 不能静默吞掉 canonical 明确拒绝的旧 actor header。
        self.assertEqual(headers["x-actor-user-id"], "must-be-rejected-downstream")
        self.assertNotIn("authorization", headers)
        self.assertNotIn("x-forwarded-for", headers)

    @override_settings(CANONICAL_AGENT_SERVICE_URL="http://canonical.test")
    def test_upstream_connection_failure_has_safe_503_without_details(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("secret-network-topology", request=request)

        with patch(
            "heritage_api.api.canonical_proxy._new_http_client",
            side_effect=lambda **_: self._mock_client(handler),
        ):
            response = self.client.get("/api/v1/threads/")

        self.assertEqual(response.status_code, 503)
        text = response.content.decode()
        self.assertNotIn("secret-network-topology", text)
        self.assertNotIn("canonical.test", text)

    @override_settings(CANONICAL_AGENT_SERVICE_URL="http://canonical.test")
    @override_settings(CANONICAL_AGENT_SERVICE_URL="http://canonical.test")
    def test_sse_is_streamed_and_preserves_cursor_header(self):
        observed = {}

        def handler(request: httpx.Request) -> httpx.Response:
            observed["headers"] = dict(request.headers)
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream", "cache-control": "no-cache"},
                content=b"id: 4\nevent: done\ndata: {}\n\n",
            )

        client_params = {}

        def new_client(**kwargs):
            client_params.update(kwargs)
            return self._mock_client(handler)

        with patch(
            "heritage_api.api.canonical_proxy._new_http_client",
            side_effect=new_client,
        ):
            response = self.client.get(
                "/api/v1/runs/run-1/events",
                HTTP_LAST_EVENT_ID="3",
                HTTP_COOKIE="sessionid=session-value",
            )
            body = b"".join(response.streaming_content)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["X-Accel-Buffering"], "no")
        self.assertEqual(observed["headers"]["last-event-id"], "3")
        self.assertEqual(body, b"id: 4\nevent: done\ndata: {}\n\n")
        # SSE 分支用 stream=True 建连；读超时必须为 None（长连接流式），
        # 不套非流式问答的 read 超时，由任务级 deadline/前端 abort 收口。
        self.assertIs(client_params.get("stream"), True)
        from heritage_api.api.canonical_proxy import _new_http_client

        streamed = _new_http_client(stream=True)
        self.assertIsNone(streamed.timeout.read)
        streamed.close()

    @override_settings(CANONICAL_AGENT_SERVICE_URL="http://canonical.test")
    def test_sse_upstream_error_is_returned_before_response_stream_starts(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"code": "RUN_NOT_FOUND"})

        with patch(
            "heritage_api.api.canonical_proxy._new_http_client",
            side_effect=lambda **_: self._mock_client(handler),
        ):
            response = self.client.get("/api/v1/runs/run-1/events")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"code": "RUN_NOT_FOUND"})

    @override_settings(CANONICAL_AGENT_SERVICE_URL="http://canonical.test")
    def test_knowledge_answer_read_timeout_covers_agent_task_ceiling(self):
        observed = {}

        def handler(request: httpx.Request) -> httpx.Response:
            observed["timeout"] = request.extensions.get("timeout")
            return httpx.Response(200, json={
                "status": "conversation", "answer": "你好", "sources": [],
            })

        with patch(
            "heritage_api.api.canonical_proxy._new_http_client",
            side_effect=lambda **_: self._mock_client(handler),
        ):
            response = self.client.post(
                "/api/v1/knowledge/answer",
                data='{"question":"你好"}',
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 200)
        timeout = observed["timeout"]
        # 必须覆盖 agent 侧问答任务上限（90s ceiling），又不能超过 gunicorn
        # worker timeout（120s），避免代理先于上游截断或 worker 先被杀。
        self.assertGreaterEqual(timeout["read"], 90.0)
        self.assertLess(timeout["read"], 120.0)
        from heritage_api.api.canonical_proxy import _KNOWLEDGE_ANSWER_READ_TIMEOUT_SECONDS

        self.assertEqual(timeout["read"], _KNOWLEDGE_ANSWER_READ_TIMEOUT_SECONDS)

    @override_settings(CANONICAL_AGENT_SERVICE_URL="http://canonical.test")
    def test_non_answer_non_sse_uses_default_client_timeout(self):
        """非问答、非 SSE 的普通代理调用不走 100s read 扩展（用客户端默认超时）。"""
        observed = {}

        def handler(request: httpx.Request) -> httpx.Response:
            observed["timeout"] = request.extensions.get("timeout")
            return httpx.Response(200, json={"threads": []})

        with patch(
            "heritage_api.api.canonical_proxy._new_http_client",
            side_effect=lambda **_: self._mock_client(handler),
        ):
            response = self.client.get("/api/v1/threads/")

        from heritage_api.api.canonical_proxy import _KNOWLEDGE_ANSWER_READ_TIMEOUT_SECONDS

        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(
            observed["timeout"]["read"], _KNOWLEDGE_ANSWER_READ_TIMEOUT_SECONDS)


class CanonicalProxyPatchTests(TestCase):
    """PATCH 同源转发（B07-C10.1）：规划草稿受控更新经网关抵达 canonical。

    缺陷回归背景：旧白名单仅 GET/POST，前端 PATCH 被网关 405 拦截，
    规划条件/勾选更新无法抵达 canonical FastAPI。
    """

    def _mock_client(self, handler):
        return httpx.Client(transport=httpx.MockTransport(handler))

    @override_settings(CANONICAL_AGENT_SERVICE_URL="http://canonical.test")
    def test_patch_is_forwarded_with_body_query_and_allow_list_headers(self):
        observed = {}

        def handler(request: httpx.Request) -> httpx.Response:
            observed["method"] = request.method
            observed["url"] = str(request.url)
            observed["body"] = request.content
            observed["headers"] = dict(request.headers)
            return httpx.Response(200, json={"draft_id": "d-1", "version": 2})

        with patch(
            "heritage_api.api.canonical_proxy._new_http_client",
            side_effect=lambda **_: self._mock_client(handler),
        ):
            response = self.client.patch(
                "/api/v1/planning/drafts/d-1?expected_version=1",
                data='{"selected_heritage_ids": []}',
                content_type="application/json",
                HTTP_COOKIE="sessionid=session-value; csrftoken=csrf-value",
                HTTP_X_CSRFTOKEN="csrf-value",
                HTTP_ORIGIN="http://testserver",
                HTTP_REFERER="http://testserver/pages/profile.html",
                HTTP_AUTHORIZATION="Bearer must-not-pass",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(observed["method"], "PATCH")
        self.assertEqual(
            observed["url"],
            "http://canonical.test/api/v1/planning/drafts/d-1?expected_version=1",
        )
        self.assertEqual(
            observed["body"], b'{"selected_heritage_ids": []}',
        )
        headers = observed["headers"]
        self.assertEqual(headers["cookie"], "sessionid=session-value; csrftoken=csrf-value")
        self.assertEqual(headers["x-csrftoken"], "csrf-value")
        self.assertEqual(headers["origin"], "http://testserver")
        self.assertNotIn("authorization", headers)

    @override_settings(CANONICAL_AGENT_SERVICE_URL="http://canonical.test")
    def test_unneeded_methods_still_405(self):
        for method in ("put", "delete", "options"):
            response = getattr(self.client, method)("/api/v1/threads/")
            self.assertEqual(response.status_code, 405, method)

    @override_settings(CANONICAL_AGENT_SERVICE_URL="http://canonical.test")
    def test_patch_upstream_failure_has_safe_503(self):
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("secret-network-topology", request=request)

        with patch(
            "heritage_api.api.canonical_proxy._new_http_client",
            side_effect=lambda **_: self._mock_client(handler),
        ):
            response = self.client.patch(
                "/api/v1/planning/drafts/d-1",
                data='{"selected_heritage_ids": []}',
                content_type="application/json",
            )

        self.assertEqual(response.status_code, 503)
        text = response.content.decode()
        self.assertNotIn("secret-network-topology", text)
        self.assertNotIn("canonical.test", text)

    @override_settings(CANONICAL_AGENT_SERVICE_URL="")
    def test_patch_without_service_configuration_fails_closed(self):
        response = self.client.patch(
            "/api/v1/planning/drafts/d-1",
            data='{"selected_heritage_ids": []}',
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 503)


class CanonicalProxyReportHeaderTests(TestCase):
    """B07-C14 HTML 报告网关契约：断言**经网关后实际存活**的头集合
    （只断言上游发了什么不够——allow-list 剥除对浏览器不可见）。"""

    def _mock_client(self, handler):
        return httpx.Client(transport=httpx.MockTransport(handler))

    def _fetch_report(self, extra_headers=None):
        upstream_headers = {
            "Content-Type": "text/html; charset=utf-8",
            "Content-Security-Policy":
                "default-src 'none'; style-src 'unsafe-inline'",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
            "Content-Disposition": "inline",
        }
        if extra_headers:
            upstream_headers.update(extra_headers)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, text="<html><body>报告</body></html>",
                                  headers=upstream_headers)

        with patch(
            "heritage_api.api.canonical_proxy._new_http_client",
            side_effect=lambda **_: self._mock_client(handler),
        ):
            return self.client.get("/api/v1/artifacts/a-1/content")

    @override_settings(CANONICAL_AGENT_SERVICE_URL="http://canonical.test")
    def test_report_security_headers_survive_the_gateway(self):
        """CSP/nosniff 在 allow-list 内：上游声明 → 浏览器实际收到。"""
        response = self._fetch_report()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Security-Policy"],
            "default-src 'none'; style-src 'unsafe-inline'",
        )
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["Content-Disposition"], "inline")

    @override_settings(CANONICAL_AGENT_SERVICE_URL="http://canonical.test")
    def test_html_response_without_xfo_gets_sameorigin_from_gateway(self):
        """text/html 上游缺省 → 网关补置 XFO SAMEORIGIN（同源 profile 页
        iframe 可挂载；XFrameOptionsMiddleware 只补缺省头、不覆盖）。"""
        response = self._fetch_report()
        self.assertEqual(response["X-Frame-Options"], "SAMEORIGIN")

    @override_settings(CANONICAL_AGENT_SERVICE_URL="http://canonical.test")
    def test_upstream_xfo_is_never_downgraded(self):
        """上游已带 XFO（如 DENY）→ 网关不覆盖（防劫持语义不放松）。"""
        response = self._fetch_report(
            extra_headers={"X-Frame-Options": "DENY"},
        )
        self.assertEqual(response["X-Frame-Options"], "DENY")

