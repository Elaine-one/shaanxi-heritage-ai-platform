# -*- coding: utf-8 -*-
"""C9：真实 Django Session/CSRF HTTP 边界 → canonical API/SSE 跨栈测试。

默认跳过：本测试在 Django 测试进程内导入 Agent 栈（langgraph/fastapi 等），
backend 默认虚拟环境只有 Django 依赖，直接运行会 1 error。只在显式设置
``CANONICAL_STACK_TESTS=1`` 时启用，要求运行环境同时具备 Django 与 Agent
依赖（见 backend/README.md 测试说明）。纯 Django 的 verify endpoint 测试
保留在 ``test_agent_auth_verify.py``，不受本开关影响。
"""
import asyncio
import os
import sys
import time
import unittest
from pathlib import Path

import httpx
from django.contrib.auth.models import User
from django.test import Client, LiveServerTestCase

# manage.py 的 sys.path 默认只含 backend；跨栈测试需把仓库根加入，才能以
# 真实 HTTP 调用 Django verify endpoint，同时使用 canonical ASGI app。
_ROOT = Path(__file__).resolve().parents[3]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

VERIFY_URL = "/api/agent-auth/verify/"
CSRF_URL = "/api/auth/csrf/"


@unittest.skipUnless(
    os.environ.get("CANONICAL_STACK_TESTS") == "1",
    "需要同时具备 Django 与 Agent（langgraph/fastapi）依赖；"
    "设 CANONICAL_STACK_TESTS=1 显式启用，详见 backend/README.md",
)
class CanonicalHttpStackTests(LiveServerTestCase):
    """真实 Django Session/CSRF HTTP 边界 → canonical API/SSE。

    Django 使用测试专用 SQLite；canonical Harness 使用显式内存 owner 与 fake
    model。重点是跨 HTTP 的 Cookie/CSRF 转发和 canonical 路由，不连真实 MySQL、
    DashScope 或生产服务。
    """

    def _build_app(self):
        from Agent.api_v1 import CanonicalDeps, create_app
        from Agent.api_v1.auth import DjangoSessionIdentityProvider
        from Agent.core.contracts import (
            HarnessDependencies, InMemoryRuntimeEventStore, for_testing,
        )
        from Agent.domain import InMemoryArtifactService, InMemoryPlanRepository
        from Agent.runtime import (
            InMemoryHeritageHarness, ModelResponse, StaticToolCatalog,
            ToolExecutor, default_context_assembler, default_transcript_resolver,
        )
        from Agent.threads import (
            InMemoryThreadRepository, InMemoryTranscriptRepository,
            MemoryRecoveryStore,
        )

        class _Model:
            def __init__(self):
                self._step = 0

            async def step(self, request):
                self._step += 1
                if self._step == 1:
                    return ModelResponse(content="local-stack-ok", token_usage=1)
                return ModelResponse(done=True, token_usage=1)

        thread_repo = InMemoryThreadRepository()
        transcript_repo = InMemoryTranscriptRepository()
        recovery_store = MemoryRecoveryStore()
        harness_deps = HarnessDependencies(
            limits=for_testing(),
            event_store=InMemoryRuntimeEventStore(),
            tool_catalog=StaticToolCatalog(),
            context_assembler=default_context_assembler(
                transcript_resolver=default_transcript_resolver(
                    thread_repo=thread_repo, transcript_repo=transcript_repo,
                )
            ),
            checkpoint_provider=recovery_store._provider,
        )
        harness = InMemoryHeritageHarness(
            deps=harness_deps,
            thread_repo=thread_repo,
            transcript_repo=transcript_repo,
            recovery_store=recovery_store,
            model=_Model(),
            executor=ToolExecutor([], default_timeout_seconds=10),
        )
        # TestClient 的 ASGI loop 会在 context exit 时关闭；禁用 keep-alive，
        # 使每次真实 Django verify HTTP 调用在该 loop 内结束，不把空闲连接
        # 带到 unittest finally 的另一个 loop。
        http_client = httpx.AsyncClient(
            timeout=5.0, limits=httpx.Limits(max_keepalive_connections=0),
        )
        identity = DjangoSessionIdentityProvider(
            f"{self.live_server_url}{VERIFY_URL}", http_client,
        )
        plan_repo = InMemoryPlanRepository()
        deps = CanonicalDeps(
            harness=harness,
            thread_repo=thread_repo,
            transcript_repo=transcript_repo,
            plan_repo=plan_repo,
            artifact_service=InMemoryArtifactService(plan_repo),
            identity_provider=identity,
        )
        return create_app(deps), http_client

    def test_session_csrf_thread_run_and_sse_over_real_django_http(self):
        from fastapi.testclient import TestClient

        user = User.objects.create_user(
            username="canonical-stack-user", password="test-only-password-2",
        )
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(user)
        csrf = browser.get(CSRF_URL).json()["csrfToken"]
        cookie = "; ".join(
            f"{key}={morsel.value}" for key, morsel in browser.cookies.items()
        )
        headers = {
            "Cookie": cookie,
            "X-CSRFToken": csrf,
            "Origin": self.live_server_url,
        }
        app, provider_client = self._build_app()
        try:
            with TestClient(app) as api:
                created = api.post("/api/v1/threads", headers=headers, json={})
                self.assertEqual(created.status_code, 201, created.text)
                thread_id = created.json()["thread_id"]
                run = api.post(
                    f"/api/v1/threads/{thread_id}/runs",
                    headers=headers, json={"user_input": "测试本地链路"},
                )
                self.assertEqual(run.status_code, 201, run.text)
                run_id = run.json()["run_id"]
                for _ in range(30):
                    current = api.get(f"/api/v1/runs/{run_id}", headers={"Cookie": cookie})
                    self.assertEqual(current.status_code, 200, current.text)
                    if current.json()["status"] == "completed":
                        break
                    time.sleep(0.05)
                self.assertEqual(current.json()["status"], "completed")
                stream = api.get(
                    f"/api/v1/runs/{run_id}/events", headers={"Cookie": cookie},
                )
                self.assertEqual(stream.status_code, 200, stream.text)
                self.assertIn("event: done", stream.text)
                transcript = api.get(
                    f"/api/v1/threads/{thread_id}/transcript", headers={"Cookie": cookie},
                )
                self.assertEqual(transcript.status_code, 200, transcript.text)
                self.assertEqual(len(transcript.json()["messages"]), 2)
        finally:
            asyncio.run(provider_client.aclose())
