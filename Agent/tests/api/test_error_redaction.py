# -*- coding: utf-8 -*-
"""Canonical API 错误回显安全边界反例（B07-C3.3）。

正式规格 §152：Error 必须具有 safe ``message`` 与可选 safe ``details``。
B07-C3.2 审核确认缺陷：``ValueError`` 全局 handler 曾用
``f"请求校验失败: {exc}"`` 把异常文本（含原始 path/query/cursor/非法 ID
原文）回显进 422 响应；同类 404/409 message 也曾拼接请求标识原文。

锁定：
- 各类非法输入（path ID / cursor / query / run ID / body 自定义
  validator）触发 422 时，响应 JSON 序列化文本不含输入原文 sentinel；
- 404/409 message 为固定文案（不再拼接请求标识原文）；
- 统一错误 payload 形状、错误码映射、认证与 owner 语义不回归；
- details 仍只承载受控形态标识（validate_id 通过）或服务端生成标识，
  RequestValidationError details 只含 loc/msg/type，且自定义 validator
  的 value_error msg（异常原文，可内嵌输入）替换为固定文案。
"""

import asyncio

import pytest
from fastapi.testclient import TestClient

from Agent.core.contracts import ErrorCode

from _identity_stub import SessionIdentityProviderStub
from test_canonical_api import _build_app, _create_thread  # 复用既有 api 测试装配


@pytest.fixture
def client():
    with TestClient(_build_app()) as c:
        yield c


def _headers(user_id="u1"):
    return SessionIdentityProviderStub.headers(user_id)


def _assert_validation_422(client, sentinel, *, url="", params=None):
    """非法输入 → 统一 422，且响应序列化文本不含输入原文。"""
    r = client.get(url, params=params, headers=_headers())
    assert r.status_code == 422, (sentinel, r.text)
    body = r.json()
    assert body["code"] == ErrorCode.VALIDATION_ERROR.value
    assert "detail" not in body
    # message 固定文案，不携带异常文本或输入原文
    assert body["message"] == "请求校验失败"
    # 整个响应（message + details 全部字段）都不回显原文 sentinel
    assert sentinel not in r.text, sentinel


class TestValidationInputNotEchoed:
    """非法输入原文不得进入 422 响应（B07-C3.3 核心反例）。"""

    def test_path_thread_id_sentinel_not_echoed(self, client):
        """非法 path Thread ID：validate_id 的 ValueError 文本（含原文）
        不再进入响应。"""
        sentinel = "LEAK_SENTINEL_PATH_123"
        _assert_validation_422(
            client, sentinel, url=f"/api/v1/threads/{sentinel}")

    def test_run_id_path_sentinel_not_echoed(self, client):
        """非法 path Run ID（events 端点）：同一 ValueError 出口不回显。"""
        sentinel = "LEAK_SENTINEL_RUN_ID_9"
        _assert_validation_422(
            client, sentinel, url=f"/api/v1/runs/{sentinel}/events")

    def test_cursor_sentinel_not_echoed(self, client):
        """非法 cursor（base64/JSON 校验失败的 ValueError 文本含原文）
        不进入响应。"""
        sentinel = "LEAK_SENTINEL_CURSOR_456"
        _assert_validation_422(
            client, sentinel, url="/api/v1/threads",
            params={"cursor": sentinel})

    def test_query_limit_sentinel_not_echoed(self, client):
        """非法 query（RequestValidationError）：details.errors 只含
        loc/msg/type，input 值与原文不回显。"""
        sentinel = "LEAK_SENTINEL_QUERY_789"
        _assert_validation_422(
            client, sentinel, url="/api/v1/threads",
            params={"limit": sentinel})

    def test_body_validator_sentinel_not_echoed(self, client):
        """非法 body 字段触发自定义 validator 的 ValueError：其异常原文
        （内嵌输入原文）经 pydantic ``value_error`` msg 进入
        details.errors 的路径同样不得回显（B07-C3.3 补强）。"""
        sentinel = "LEAK_SENTINEL_BODY_111"
        r = client.post(
            "/api/v1/plans/00000000-0000-0000-0000-0000000000f3/revisions",
            json={"payload": {},
                  "expected_base_revision_id": sentinel},
            headers=_headers())
        assert r.status_code == 422, r.text
        body = r.json()
        assert body["code"] == ErrorCode.VALIDATION_ERROR.value
        assert body["message"] == "请求校验失败"
        assert sentinel not in r.text, sentinel


class TestFixedMessages:
    """404/409 message 为固定文案：不拼接请求标识原文。"""

    def test_thread_not_found_message_is_fixed(self, client):
        """合法形态但不存在的 thread_id → 404，message 不含该 ID 原文。"""
        missing = "00000000-0000-0000-0000-0000000000f1"
        r = client.get(f"/api/v1/threads/{missing}", headers=_headers())
        assert r.status_code == 404
        body = r.json()
        assert body["code"] == ErrorCode.THREAD_NOT_FOUND.value
        assert body["message"] == "Thread 不存在"

    def test_thread_busy_message_is_fixed(self, client):
        """同 Thread 并发第二个 Run → 409，message 不含 thread_id/run_id
        原文；占用 Run 经 details.active_run_id（服务端标识）传递。"""

        class HangingModel:
            async def step(self, request):
                await asyncio.Event().wait()

        with TestClient(_build_app(HangingModel())) as c:
            tid = None
            r = c.post("/api/v1/threads", json={"display_metadata": {}},
                       headers=_headers())
            assert r.status_code == 201, r.text
            tid = r.json()["thread_id"]
            r1 = c.post(f"/api/v1/threads/{tid}/runs",
                        json={"user_input": "hi"}, headers=_headers())
            assert r1.status_code == 201, r1.text
            r2 = c.post(f"/api/v1/threads/{tid}/runs",
                        json={"user_input": "again"}, headers=_headers())
            assert r2.status_code == 409
            body = r2.json()
            assert body["code"] == ErrorCode.THREAD_BUSY.value
            assert body["message"] == "对话正被另一个运行占用"
            # 服务端生成的占用 Run 标识仍经 details 传递（busy 适配契约）
            assert body["details"]["active_run_id"] == r1.json()["run_id"]
            assert body["details"]["thread_id"] == tid

    def test_thread_without_plan_message_is_fixed(self, client):
        """无 Plan 的 Thread 查 Plan → 404，message 固定文案。"""
        r = client.post("/api/v1/threads", json={"display_metadata": {}},
                        headers=_headers())
        tid = r.json()["thread_id"]
        r = client.get(f"/api/v1/threads/{tid}/plan", headers=_headers())
        assert r.status_code == 404
        body = r.json()
        assert body["code"] == ErrorCode.PLAN_REVISION_NOT_FOUND.value
        assert body["message"] == "该 Thread 无 Plan"

    def test_revision_conflict_message_is_fixed(self, client):
        """过期 expected base → 409，message 固定文案；期望 base 与当前
        committed 经 details（canonical 受控形态）传递，不进 message。"""
        tid = _create_thread(client, user_id="u1")
        r = client.post(f"/api/v1/threads/{tid}/plan", headers=_headers())
        assert r.status_code == 201, r.text
        plan_id = r.json()["plan_id"]
        r = client.post(f"/api/v1/plans/{plan_id}/revisions",
                        json={"payload": {"days": 3}}, headers=_headers())
        assert r.status_code == 201, r.text
        rev1 = r.json()["revision_id"]
        for action in ("preview", "approve", "commit"):
            rr = client.post(
                f"/api/v1/plans/{plan_id}/revisions/{rev1}/resolve",
                json={"action": action}, headers=_headers())
            assert rr.status_code == 200, (action, rr.text)
        # 第二条用过期 base（None != 当前 committed）→ 409
        r = client.post(f"/api/v1/plans/{plan_id}/revisions",
                        json={"payload": {"days": 4},
                              "expected_base_revision_id": None},
                        headers=_headers())
        assert r.status_code == 409, r.text
        body = r.json()
        assert body["code"] == ErrorCode.PLAN_REVISION_CONFLICT.value
        assert body["message"] == "Base Revision 不一致"
        assert body["details"]["committed_revision_id"] == rev1
        assert body["details"]["expected_base_revision_id"] is None


class TestNoRegression:
    """合法请求与既有语义零回归（同文件轻量锚点；全量覆盖在既有测试）。"""

    def test_valid_requests_still_succeed(self, client):
        r = client.post("/api/v1/threads", json={"display_metadata": {}},
                        headers=_headers())
        assert r.status_code == 201
        tid = r.json()["thread_id"]
        r = client.get("/api/v1/threads", headers=_headers())
        assert r.status_code == 200
        assert any(t["thread_id"] == tid
                   for t in r.json()["threads"])

    def test_error_payload_shape_unchanged(self, client):
        """统一 HarnessError payload 形状不回归（键集合固定）。"""
        r = client.get("/api/v1/threads/00000000-0000-0000-0000-0000000000f2",
                       headers=_headers())
        assert set(r.json()) == {
            "code", "message", "retryable", "details",
            "run_id", "correlation_id",
        }

    def test_unauthenticated_still_401(self, client):
        """认证边界不回归：无 session → 401（先于任何校验/回显）。"""
        r = client.get("/api/v1/threads/LEAK_SENTINEL_PATH_123")
        assert r.status_code == 401
        assert r.json()["code"] == ErrorCode.UNAUTHENTICATED.value
