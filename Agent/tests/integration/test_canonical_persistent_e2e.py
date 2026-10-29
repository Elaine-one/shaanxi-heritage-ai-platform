# -*- coding: utf-8 -*-
"""canonical 持久化组合根端到端闭环测试（B07-C3.2）。

用 ``build_canonical_persistent_composition``（生产组合根，真实 MySQL
``heritage_agent_v1``）装配 canonical app，经 **HTTP API 层**走完整闭环：
创建 Thread → Run → waiting interaction → resume → 终态 → Transcript 查询
→ SSE 事件回放与 Last-Event-ID 续传 → 进程重建（关闭组合根后重建）后 API
可读回状态。既有 ``test_mysql_persistent_harness.py`` 覆盖 harness 协议层
（多实例取消传播/执行租约/孤儿回收），本文件补 **组合根 + API 面**的端到端
组合验证。

如实边界：
- cancel 收敛/租约释放场景使用每步让出协作窗口的确定性模型——验证的是
  canonical 语义（取消确认 → 原执行 task 收敛 → 租约释放 → 同 Thread
  可再启动），不是真实 LLM 时延；
- 永挂模型场景（租约不释放 → 后续 Run 稳定 409）验证取消确认后、收敛前
  的执行占用守卫，测试数据由定向 DELETE 清理。

安全边界：连接库精确等于 ``heritage_agent_v1``；随机 user/thread 标识；
结束定向 DELETE 本测试数据；绝不 TRUNCATE/DROP/ALTER schema；不读写业务库
heritage_db 的任何对象。
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

# 复用 contract 层 fake model 与 api 层身份替身（仅确定性替身）。
_CONTRACT_DIR = Path(__file__).resolve().parents[1] / "contract"
if str(_CONTRACT_DIR) not in sys.path:
    sys.path.insert(0, str(_CONTRACT_DIR))
_API_DIR = Path(__file__).resolve().parents[1] / "api"
if str(_API_DIR) not in sys.path:
    sys.path.insert(0, str(_API_DIR))

from Agent.api_v1 import create_app  # noqa: E402
from Agent.bootstrap.composition import (  # noqa: E402
    build_canonical_persistent_composition,
)
from Agent.core.contracts import ErrorCode  # noqa: E402
from Agent.runtime import ModelResponse, ToolExecutor  # noqa: E402

from _identity_stub import SessionIdentityProviderStub  # noqa: E402
from _runtime_fakes import FakeModel  # noqa: E402


def _db_env_ready() -> tuple[bool, str]:
    required = [
        "AGENT_DB_HOST",
        "AGENT_DB_PORT",
        "AGENT_DB_NAME",
        "AGENT_DB_USER",
        "AGENT_DB_PASSWORD",
        "AGENT_DB_POOL_SIZE",
    ]
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        return False, "缺少环境变量: " + ", ".join(missing)
    if os.environ["AGENT_DB_NAME"].strip() != "heritage_agent_v1":
        return False, "AGENT_DB_NAME 不是授权库名 heritage_agent_v1"
    return True, "ok"


_GATE = _db_env_ready()
requires_mysql = pytest.mark.skipif(
    not _GATE[0], reason=f"MySQL 集成测试前置不满足: {_GATE[1]}"
)

pytestmark = [requires_mysql]


class _SlowModel:
    """首步长 sleep 的脚本模型（供取消收敛场景留出协作窗口）。

    首步 ``first_step_seconds`` 远大于测试线程发起下一请求的延迟：确保
    轮询观察到 running、cancel 到达时执行循环仍在此步内；步数上限内
    不会自然触顶。"""
    # 注意：测试线程与 portal loop 异步——POST 返回后 loop 空闲时 task
    # 会连续执行，短步模型会在下一个请求到达前跑完。

    def __init__(self, first_step_seconds: float = 1.5, steps: int = 3):
        self._first = first_step_seconds
        self._steps = steps
        self._cursor = 0

    async def step(self, request):
        if self._cursor >= self._steps:
            return ModelResponse(content="", done=True)
        self._cursor += 1
        if self._cursor == 1:
            await asyncio.sleep(self._first)
        else:
            await asyncio.sleep(0.05)
        return ModelResponse(content=f"第{self._cursor}步", token_usage=1)


class _HangingModel:
    """永挂模型：step 永不返回（验证取消确认后、收敛前的租约守卫）。"""

    async def step(self, request):
        await asyncio.Event().wait()


class _E2ESession:
    """一个测试的组合根会话：canonical TestClient + 定向清理登记。

    ``AGENT_RUN_*`` 显式测试字面量（与 ``for_testing()`` 同值）：组合根
    fail-closed 读取运行时限制，缺失即抛错——测试注入显式配置而非默认放行。
    """

    _RT_LIMITS = {
        "AGENT_RUN_MAX_MODEL_STEPS": "8",
        "AGENT_RUN_MAX_TOOL_ROUNDS": "8",
        # 该键曾带 default=30（静默回退），已按"所有 limit 必填"移除 →
        # 测试须显式给值，不再依赖隐式默认。
        "AGENT_RUN_MAX_PLANNING_TOOL_ROUNDS": "30",
        "AGENT_RUN_WALL_CLOCK_SECONDS": "300",
        "AGENT_RUN_TOKEN_BUDGET": "128000",
        "AGENT_RUN_TOOL_TIMEOUT_SECONDS": "30",
        "AGENT_RUN_TOOL_RETRY_LIMIT": "2",
        "AGENT_RUN_TOOL_RETRY_BACKOFF_SECONDS": "1",
        "AGENT_RUN_EVENT_RETENTION_SECONDS": "3600",
    }

    def __init__(self, model, *, cleanup_on_exit: bool = True):
        stub = SessionIdentityProviderStub()
        stub.add_user("u1")
        self.user_id = "u1"
        self._cleanup_on_exit = cleanup_on_exit
        env = {**os.environ, **self._RT_LIMITS}
        self.composition = build_canonical_persistent_composition(
            env=env,
            model=model,
            executor=ToolExecutor([], default_timeout_seconds=10),
            identity_provider=stub,
        )
        pool = self.composition.persistence.pool
        assert pool.database == "heritage_agent_v1"
        self._client = TestClient(create_app(self.composition.deps))
        self._thread_ids: list[str] = []

    def __enter__(self):
        self._client.__enter__()
        return self

    def __exit__(self, *exc):
        self._client.__exit__(*exc)
        if self._cleanup_on_exit:
            # 定向清理本测试数据（绝不 TRUNCATE/DROP/ALTER schema）
            with self.composition.persistence.pool.transaction() as cur:
                for tid in self._thread_ids:
                    cur.execute(
                        "DELETE FROM transcript_messages WHERE thread_id = %s",
                        (tid,))
                    cur.execute(
                        "DELETE FROM recovery_checkpoints WHERE thread_id = %s",
                        (tid,))
                    cur.execute(
                        "DELETE FROM runtime_events WHERE thread_id = %s",
                        (tid,))
                    from Agent.tests.fixtures.archive_cleanup import clear_fixture_archives
                    clear_fixture_archives(cur, thread_id=tid)
                    cur.execute("DELETE FROM runs WHERE thread_id = %s", (tid,))
                    cur.execute(
                        "DELETE FROM threads WHERE thread_id = %s", (tid,))
        # C8 组合根所有权契约：含异步 owner（如 ProviderRuntimeModel 的
        # HTTP client）时同步 close() 会在零部分清理前拒绝，须走 aclose()；
        # aclose 幂等且兼容纯同步组合根。
        if self.composition.async_closeables:
            asyncio.run(self.composition.aclose())
        else:
            self.composition.close()

    # ── 登记与请求辅助 ────────────────────────────────────────────────

    def track_thread(self, thread_id: str) -> None:
        self._thread_ids.append(thread_id)

    def headers(self):
        return SessionIdentityProviderStub.headers(self.user_id)

    def create_thread(self) -> str:
        r = self._client.post("/api/v1/threads", headers=self.headers())
        assert r.status_code == 201, r.text
        tid = r.json()["thread_id"]
        self.track_thread(tid)
        return tid

    def create_run(self, thread_id: str, user_input: str):
        r = self._client.post(f"/api/v1/threads/{thread_id}/runs",
                              json={"user_input": user_input},
                              headers=self.headers())
        return r

    def get_run(self, run_id: str) -> dict:
        r = self._client.get(f"/api/v1/runs/{run_id}", headers=self.headers())
        assert r.status_code == 200, r.text
        return r.json()

    def poll_run(self, run_id: str, predicate, *, timeout=8.0, trace=False) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            snapshot = self.get_run(run_id)
            if trace:
                print(f"[poll] {time.monotonic():.3f} {snapshot['status']}",
                      flush=True)
            if predicate(snapshot):
                return snapshot
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"Run {run_id} 未在 {timeout}s 内满足条件: {snapshot}"
                    f"{self._run_error_detail(run_id)}")
            time.sleep(0.05)

    def _run_error_detail(self, run_id: str) -> str:
        """超时诊断：读 runs 行的持久化 error 字段与事件轨迹（存在时）。"""
        try:
            with self.composition.persistence.pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT status, error_code, error_message "
                        "FROM runs WHERE run_id = %s", (run_id,))
                    row = cur.fetchone()
                    if row is None:
                        return ""
                    detail = f"; error={row[1]}: {row[2]}"
                    cur.execute(
                        "SELECT event_id, type FROM runtime_events "
                        "WHERE run_id = %s ORDER BY event_id", (run_id,))
                    types = [r[1] for r in cur.fetchall()]
                    if types:
                        detail += f"; events={types}"
                    return detail
        except Exception:  # noqa: BLE001  诊断读取失败不掩盖原断言
            return ""


@contextmanager
def e2e_session(model, *, cleanup_on_exit: bool = True):
    with _E2ESession(model, cleanup_on_exit=cleanup_on_exit) as session:
        yield session


def _completed_script():
    return [ModelResponse(content="回答", token_usage=5),
            ModelResponse(content="好的。", done=True, token_usage=5)]


def _interaction_script():
    return [
        ModelResponse(request_interaction=True, interaction_prompt="请确认行程",
                      interaction_options=["确认", "取消"], token_usage=3),
        ModelResponse(content="已确认", done=True, token_usage=3),
    ]


def _sse_ids(text: str) -> list[int]:
    return [int(m) for m in re.findall(r"^id: (\d+)$", text, re.M)]


class TestCanonicalPersistentEndToEnd:
    def test_full_flow_thread_run_wait_resume_transcript_sse(self):
        """创建 → Run → waiting → resume → 终态 → Transcript → 列表 →
        SSE 回放与 Last-Event-ID 续传，全部经 HTTP API 与真实 MySQL。"""
        with e2e_session(FakeModel(_interaction_script())) as s:
            tid = s.create_thread()
            r = s.create_run(tid, "帮我规划")
            assert r.status_code == 201, r.text
            run_id = r.json()["run_id"]

            waiting = s.poll_run(
                run_id,
                lambda snap: snap["status"] == "waiting_for_user"
                and snap["interaction_id"],
            )
            interaction_id = waiting["interaction_id"]

            r2 = s._client.post(
                f"/api/v1/runs/{run_id}/interactions/{interaction_id}/resume",
                json={"answer": "确认"}, headers=s.headers())
            assert r2.status_code == 200, r2.text
            assert r2.json()["run_id"] == run_id  # resume 同一 Run，不新建

            final = s.poll_run(
                run_id, lambda snap: snap["status"] == "completed")
            assert final["interaction_id"] is None

            # Transcript：用户消息 + assistant 回复，经持久化 store 读回
            r3 = s._client.get(f"/api/v1/threads/{tid}/transcript",
                               headers=s.headers())
            assert r3.status_code == 200
            messages = r3.json()["messages"]
            assert messages[0]["role"] == "user"
            assert messages[0]["content"] == "帮我规划"
            assert messages[-1]["role"] == "assistant"
            assert messages[-1]["content"] == "已确认"

            # 历史列表（B07-C3.1 语义）：Run 活动 touch 后该 Thread 在列
            r4 = s._client.get("/api/v1/threads", headers=s.headers())
            assert r4.status_code == 200
            listed = {t["thread_id"] for t in r4.json()["threads"]}
            assert tid in listed
            own = next(t for t in r4.json()["threads"]
                       if t["thread_id"] == tid)
            assert own["status"] == "active"
            assert own["user_id"] == s.user_id

            # SSE 全量回放：id 严格升序、含 done、流终止
            full = s._client.get(f"/api/v1/runs/{run_id}/events",
                                 headers=s.headers())
            assert full.status_code == 200
            assert "text/event-stream" in full.headers["content-type"]
            ids = _sse_ids(full.text)
            assert ids == sorted(ids) and ids
            assert "event: done" in full.text

            # Last-Event-ID 续传：从首个事件之后重放，无重复
            replayed = s._client.get(
                f"/api/v1/runs/{run_id}/events",
                headers={**s.headers(), "Last-Event-ID": str(ids[0])})
            assert replayed.status_code == 200
            replay_ids = _sse_ids(replayed.text)
            assert replay_ids
            assert all(i > ids[0] for i in replay_ids)
            assert set(replay_ids) < set(ids)

    def test_restart_rebuild_readback_via_api(self):
        """关闭组合根后重建（新连接池、新 Harness），API 读回全部状态。"""
        with e2e_session(FakeModel(_completed_script()),
                         cleanup_on_exit=False) as s:
            tid = s.create_thread()
            r = s.create_run(tid, "你好")
            assert r.status_code == 201, r.text
            run_id = r.json()["run_id"]
            s.poll_run(run_id, lambda snap: snap["status"] == "completed")
            before_thread = s.get_run(run_id)
            before_msgs = s._client.get(
                f"/api/v1/threads/{tid}/transcript", headers=s.headers()).json()
        # ↑ __exit__ 已 close（连接池释放），数据保留；以下为全新组合根，
        #   由它读回状态并负责定向清理。

        with e2e_session(FakeModel([])) as s2:  # 空脚本：不再执行任何 Run
            s2.track_thread(tid)
            r = s2._client.get(f"/api/v1/threads/{tid}", headers=s2.headers())
            assert r.status_code == 200, r.text
            assert r.json()["thread_id"] == tid
            assert r.json()["status"] == "active"
            assert r.json()["updated_at"]

            after_run = s2.get_run(run_id)
            assert after_run["run_id"] == before_thread["run_id"]
            assert after_run["status"] == "completed"
            assert after_run["thread_id"] == tid

            after_msgs = s2._client.get(
                f"/api/v1/threads/{tid}/transcript", headers=s2.headers()).json()
            assert after_msgs == before_msgs

            # 历史列表同样可读回（重建后的 list_page）
            r3 = s2._client.get("/api/v1/threads", headers=s2.headers())
            assert tid in {t["thread_id"] for t in r3.json()["threads"]}

    def test_busy_guard_via_api_second_run_conflict(self):
        """同 Thread 并发第二个 Run → 409（执行占用守卫经 API 面生效）。

        B07-C3.4 安全边界反例（真实 MySQL + persistent 组合根 + HTTP）：
        busy 响应 message 为固定文案，不拼接 Thread ID / active Run ID；
        资源标识只经受控 details 传递；第二个请求不得改变首个 Run 的
        状态与执行租约。

        如实边界：本地执行的合作式取消端点会 ``await`` 原执行 task 收敛后
        才返回（跨实例的"取消确认后、收敛前稳定 409"窗口由
        ``test_mysql_persistent_harness.py`` 双实例反例覆盖），永挂模型下
        cancel 端点不返回——故本测试只验证并发占用守卫本身。
        """

        def _run_row(run_id: str):
            with s.composition.persistence.pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT status, execution_token FROM runs "
                        "WHERE run_id = %s", (run_id,))
                    return cur.fetchone()

        with e2e_session(_HangingModel()) as s:
            tid = s.create_thread()
            r1 = s.create_run(tid, "第一个")
            assert r1.status_code == 201, r1.text
            run_id = r1.json()["run_id"]
            lease_before = _run_row(run_id)
            assert lease_before is not None
            assert lease_before[1], "首个 Run 创建后执行租约必须非空"

            r2 = s.create_run(tid, "第二个")
            assert r2.status_code == 409, r2.text
            body = r2.json()
            assert body["code"] == ErrorCode.THREAD_BUSY.value
            # message 固定文案：不含 Thread ID / active Run ID 原文
            # （B07-C3.4 安全边界）
            assert body["message"] == "对话正被另一个运行占用"
            assert tid not in body["message"]
            assert run_id not in body["message"]
            # 资源标识只经受控 details 传递（服务端生成/回显的标识）
            assert body["details"]["thread_id"] == tid
            assert body["details"]["active_run_id"] == run_id
            # 首个 Run 的状态与执行租约未被第二次请求改变：租约 token
            # 不变（且创建时非空）；业务状态保持 nonterminal（未收敛，
            # queued→running 的异步推进不影响 token 稳定性断言）
            lease_after = _run_row(run_id)
            assert lease_after[1] == lease_before[1]
            assert lease_after[0] in ("queued", "running")
            assert s.get_run(run_id)["status"] in ("queued", "running")

    def test_cancel_waits_for_convergence_then_releases_lease(self):
        """合作式取消经 API：cancel 返回即原执行 task 已收敛、租约已释放，
        同 Thread 可立即再启动（取消 Run 不投影 assistant 成功消息）。"""
        with e2e_session(_SlowModel()) as s:
            tid = s.create_thread()
            r1 = s.create_run(tid, "会被取消")
            assert r1.status_code == 201, r1.text
            run_id = r1.json()["run_id"]
            s.poll_run(run_id, lambda snap: snap["status"] == "running")

            r2 = s._client.post(f"/api/v1/runs/{run_id}/cancel",
                                json={}, headers=s.headers())
            assert r2.status_code == 200, r2.text
            assert r2.json()["status"] == "cancelled"  # 收敛后返回

            # 租约已释放：同 Thread 新 Run 立即可启动
            r3 = s.create_run(tid, "再来一个")
            assert r3.status_code == 201, r3.text
            new_run_id = r3.json()["run_id"]
            assert new_run_id != run_id
            final = s.poll_run(new_run_id,
                               lambda snap: snap["status"] == "completed")
            assert final["run_id"] == new_run_id
            # 被取消 Run 无成功投影；两个 Run 各自的用户消息在列
            msgs = s._client.get(f"/api/v1/threads/{tid}/transcript",
                                 headers=s.headers()).json()["messages"]
            roles = [m["role"] for m in msgs]
            assert roles.count("user") == 2


class TestCanonicalPersistentHealth:
    def test_ready_reports_mysql_probe_healthy(self):
        """组合根 readiness：真实 MySQL 探针（连接 + 迁移账本）报 healthy。"""
        with e2e_session(FakeModel(_completed_script())) as s:
            r = s._client.get("/api/v1/health/ready")
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["status"] == "ready"
            checks = {c["name"]: c for c in body["checks"]}
            assert checks
            for check in checks.values():
                assert check["healthy"] is True, check


class TestClosedCompositionFailClosed:
    def test_api_after_composition_close_returns_fixed_500(self):
        """B07-C3.6：组合根关闭后 API 不得静默使用已关闭池——请求经 500
        兜底返回固定文案，内部异常文本（含建连失败 host/库名形态）不回显。

        ``raise_server_exceptions=False`` 以真实服务器视角断言（ServerError
        中间件对兜底 handler 的响应仍会向开发期 TestClient re-raise）。"""
        with e2e_session(FakeModel(_completed_script()),
                         cleanup_on_exit=False) as s:
            tid = s.create_thread()
            server_client = TestClient(s._client.app,
                                       raise_server_exceptions=False)
            asyncio.run(s.composition.aclose())  # 异步 owner 与连接池一并关闭
            with server_client:
                r = server_client.get(f"/api/v1/threads/{tid}",
                                      headers=s.headers())
            assert r.status_code == 500, r.text
            body = r.json()
            assert body["message"] == "服务器内部错误"
            assert body["code"] == ErrorCode.TOOL_ERROR.value
            # 内部异常文本不回显到 HTTP 出口（B07-C3.3 边界在关闭场景保持）
            assert tid not in r.text
            assert "heritage_agent_v1" not in r.text
            assert "mysql" not in r.text.lower()
            assert "Traceback" not in r.text

        # 关闭的池已不可用：由新 session 定向清理本测试数据
        with e2e_session(FakeModel([])) as s2:
            s2.track_thread(tid)
