# -*- coding: utf-8 -*-
"""canonical 模型 provider × 持久化组合根端到端测试（；全 Mock 零网络）。

复用 ``test_canonical_persistent_e2e`` 的组合根会话脚手架（真实 MySQL
``heritage_agent_v1``），模型侧为 ``ProviderRuntimeModel`` + 脚本化
``ModelProvider`` 替身，验证 provider 失败/成功/取消语义经持久化 Run
生命周期与 Transcript 落库不回归：

- provider 成功 → Run COMPLETED、assistant 正常进 Transcript、无 error_code；
- provider 失败 → Run FAILED、runs 表 error_code/error_message 落库为统一
 错误码与固定安全文案、无虚假 assistant 成功 Transcript；
- 可重试失败重试后成功（重试经 ProviderRuntimeModel 统一控制）；
- done 前取消 → CANCELLED、执行租约释放、同 Thread 可再启动。
"""

from __future__ import annotations

import asyncio
import time

import pytest

from Agent.runtime.model_provider import (
    ModelCallResult,
    ModelProviderFailureError,
    ModelProviderFailureKind,
    ModelTokenUsage,
    ProviderRuntimeModel,
)

from test_canonical_persistent_e2e import e2e_session, requires_mysql

pytestmark = [pytest.mark.integration, requires_mysql]


class FakeProvider:
    """脚本化 ``ModelProvider`` 替身（与 contract/api 层同构）。"""

    def __init__(self, script):
        self._script = list(script)
        self.requests = []

    async def complete(self, request):
        self.requests.append(request)
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def stream(self, request):
        raise NotImplementedError

    async def aclose(self):
        pass


class SlowProvider:
    """首步长 sleep 的 provider（供取消收敛场景留出协作窗口）。"""

    def __init__(self, first_step_seconds: float = 1.5):
        self._first = first_step_seconds
        self.calls = 0

    async def complete(self, request):
        self.calls += 1
        if self.calls == 1:
            await asyncio.sleep(self._first)
            return ModelCallResult(content="第一步", finish_reason="stop",
                                   usage=ModelTokenUsage(2, 3, 5))
        return ModelCallResult(content="done", finish_reason="stop",
                               usage=ModelTokenUsage(2, 3, 5))

    def stream(self, request):
        raise NotImplementedError

    async def aclose(self):
        pass


def _run_row(session, run_id: str):
    with session.composition.persistence.pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, error_code, error_message FROM runs "
                "WHERE run_id = %s", (run_id,))
            return cur.fetchone()


def _poll_run(session, run_id: str, status: str, *, timeout: float = 8.0):
    deadline = time.monotonic() + timeout
    while True:
        snapshot = session.get_run(run_id)
        if snapshot["status"] == status:
            return snapshot
        assert time.monotonic() < deadline, snapshot
        time.sleep(0.05)


def _transcript(session, thread_id: str):
    r = session._client.get(f"/api/v1/threads/{thread_id}/transcript",
                            headers=session.headers())
    assert r.status_code == 200, r.text
    return r.json()["messages"]


class TestProviderModelPersistentE2E:
    def test_success_run_persists_transcript_without_error(self):
        provider = FakeProvider([
            ModelCallResult(content="持久化回答", finish_reason="stop",
                            usage=ModelTokenUsage(2, 3, 5)),
        ])
        with e2e_session(ProviderRuntimeModel(provider, context_window_tokens=131072)) as s:
            tid = s.create_thread()
            r = s.create_run(tid, "你好")
            assert r.status_code == 201, r.text
            run_id = r.json()["run_id"]
            _poll_run(s, run_id, "completed")

            row = _run_row(s, run_id)
            assert row is not None
            assert row[0] == "completed"
            assert row[1] is None and row[2] is None  # 无 error 落库

            msgs = _transcript(s, tid)
            assert msgs[0]["role"] == "user"
            assert msgs[0]["content"] == "你好"
            assert msgs[-1]["role"] == "assistant"
            assert msgs[-1]["content"] == "持久化回答"

    def test_provider_failure_persists_unified_error(self):
        provider = FakeProvider([
            ModelProviderFailureError(ModelProviderFailureKind.UNAVAILABLE),
        ])
        with e2e_session(ProviderRuntimeModel(provider, max_retries=0, context_window_tokens=131072)) as s:
            tid = s.create_thread()
            r = s.create_run(tid, "会失败")
            assert r.status_code == 201, r.text
            run_id = r.json()["run_id"]
            _poll_run(s, run_id, "failed")

            row = _run_row(s, run_id)
            assert row[0] == "failed"
            assert row[1] == "MODEL_PROVIDER_UNAVAILABLE"
            # 固定安全文案（max_retries=0 时可重试失败即刻标记重试耗尽）
            assert row[2] == "模型服务暂时不可用，请稍后重试（重试已耗尽）"
            # 无虚假 assistant 成功 Transcript
            msgs = _transcript(s, tid)
            assert all(m["role"] != "assistant" for m in msgs)

    def test_provider_retry_then_success(self):
        provider = FakeProvider([
            ModelProviderFailureError(ModelProviderFailureKind.TIMEOUT),
            ModelCallResult(content="重试后成功", finish_reason="stop",
                            usage=ModelTokenUsage(2, 3, 5)),
        ])
        with e2e_session(ProviderRuntimeModel(
                provider, max_retries=2, retry_backoff_seconds=0.001,
                context_window_tokens=131072)) as s:
            tid = s.create_thread()
            r = s.create_run(tid, "重试场景")
            assert r.status_code == 201, r.text
            run_id = r.json()["run_id"]
            _poll_run(s, run_id, "completed")
            assert len(provider.requests) == 2
            msgs = _transcript(s, tid)
            assert msgs[-1]["content"] == "重试后成功"

    def test_cancel_before_done_releases_lease(self):
        """done 前取消 → CANCELLED；cancel 返回即收敛、租约释放、同 Thread
 可再启动；被取消 Run 不投影 assistant 成功消息。"""
        with e2e_session(ProviderRuntimeModel(SlowProvider(1.5), context_window_tokens=131072)) as s:
            tid = s.create_thread()
            r1 = s.create_run(tid, "会被取消")
            assert r1.status_code == 201, r1.text
            run_id = r1.json()["run_id"]
            _poll_run(s, run_id, "running")

            r2 = s._client.post(f"/api/v1/runs/{run_id}/cancel", json={},
                                headers=s.headers())
            assert r2.status_code == 200, r2.text
            assert r2.json()["status"] == "cancelled"

            row = _run_row(s, run_id)
            assert row[0] == "cancelled"
            assert all(m["role"] != "assistant" for m in _transcript(s, tid))

            # 租约已释放：同 Thread 新 Run 立即可启动并完成
            r3 = s.create_run(tid, "再来一个")
            assert r3.status_code == 201, r3.text
            new_run_id = r3.json()["run_id"]
            assert new_run_id != run_id
            _poll_run(s, new_run_id, "completed")
