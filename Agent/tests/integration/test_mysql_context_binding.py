# -*- coding: utf-8 -*-
""" MySQL 集成：persistent Harness 的 Run 也必须经过上下文组装与
能力筛选——证明接线存在于真实持久化路径，而非仅内存实现或 mock。

证明目标（如实边界）：
- 经 MySQL 全持久化 owner（runs/transcript/threads）执行的 Run，模型收到的
 ``ModelRequest.context`` 由 ContextAssembler 组装（canonical 引用 + 同
 Thread 授权窗口正文——窗口正文经精确读取协议按显式 ID 集合取数，
 窗口外正文不进入模型输入），``allowed_tools``
 来自 ToolCatalog capability 过滤；
- 组装依赖异常时 Run 落统一 FAILED（VALIDATION_ERROR 固定文案），模型从未
 被调用，无部分 assistant Transcript 写入。

安全边界与既有 MySQL 集成测试一致：精确等于 ``heritage_agent_v1`` 库、
随机前缀、结束定向 DELETE、绝不 TRUNCATE/DROP/ALTER。
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

import pytest

# 复用 contract 层测试替身（仅确定性 fake，不连真实模型）。
_CONTRACT_DIR = Path(__file__).resolve().parents[1] / "contract"
if str(_CONTRACT_DIR) not in sys.path:
    sys.path.insert(0, str(_CONTRACT_DIR))

from Agent.core.contracts import (  # noqa: E402
    ContextSource,
    ErrorCode,
    HarnessDependencies,
    RunStatus,
    ToolDescriptor,
    for_testing,
    new_message_id,
    new_thread_id,
)
from Agent.infrastructure.persistence import (  # noqa: E402
    PersistenceComponents,
    build_persistence_components,
    load_persistence_config,
)
from Agent.runtime import (  # noqa: E402
    AsyncTool,
    ModelResponse,
    PersistentHeritageHarness,
    StartRunCommand,
    ToolExecutor,
    default_context_assembler,
    default_transcript_resolver,
)
from Agent.threads.models import (  # noqa: E402
    MessageRole,
    ThreadMetadata,
    TranscriptMessage,
)

from _runtime_fakes import (  # noqa: E402
    FakeModel,
    catalog_for_executor,
)

_TERMINAL = {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}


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


@pytest.fixture(scope="module")
def comps() -> PersistenceComponents:
    components = build_persistence_components(load_persistence_config())
    assert components.pool.database == "heritage_agent_v1"
    yield components
    components.close()


@pytest.fixture
def user_id() -> str:
    return f"ituser-{uuid.uuid4().hex[:12]}"


@pytest.fixture
def cleanup(comps, user_id):
    """定向清理：登记本测试创建的 thread/run 标识，结束逐一 DELETE；
 绝不 TRUNCATE/DROP/ALTER schema；未登记对象不触碰。"""
    created: dict[str, list[str]] = {"threads": [], "runs": []}
    yield created
    with comps.pool.transaction() as cur:
        for tid in created["threads"]:
            cur.execute(
                "DELETE FROM transcript_messages WHERE thread_id = %s", (tid,))
            cur.execute(
                "DELETE FROM recovery_checkpoints WHERE thread_id = %s", (tid,))
            cur.execute(
                "DELETE FROM runtime_events WHERE thread_id = %s", (tid,))
            from Agent.tests.fixtures.archive_cleanup import clear_fixture_archives
            clear_fixture_archives(cur, thread_id=tid)
            cur.execute("DELETE FROM runs WHERE thread_id = %s", (tid,))
            cur.execute("DELETE FROM threads WHERE thread_id = %s", (tid,))
        for run_id in created["runs"]:
            cur.execute(
                "DELETE FROM runtime_events WHERE run_id = %s", (run_id,))
            from Agent.tests.fixtures.archive_cleanup import clear_fixture_archives
            clear_fixture_archives(cur, run_id=run_id)
            cur.execute("DELETE FROM runs WHERE run_id = %s", (run_id,))


class _BoomAssembler:
    def assemble(self, request):
        raise RuntimeError("组装器内部故障")


def _echo_tool():
    async def _echo(**kwargs):
        return {"echoed": kwargs}

    return AsyncTool(
        descriptor=ToolDescriptor(
            name="echo", description="测试工具",
            input_schema={"type": "object"}, timeout_seconds=10,
        ),
        func=_echo,
    )


def _harness(comps, model, executor, *, assembler=None):
    deps = HarnessDependencies(
        limits=for_testing(),
        event_store=comps.event_store,
        tool_catalog=catalog_for_executor(executor),
        context_assembler=(
            assembler
            if assembler is not None
            else default_context_assembler(
                transcript_resolver=default_transcript_resolver(
                    thread_repo=comps.thread_store,
                    transcript_repo=comps.transcript_store,
                )
            )
        ),
        checkpoint_provider=comps.checkpoint_provider,
    )
    return PersistentHeritageHarness(
        deps=deps,
        run_store=comps.run_store,
        thread_repo=comps.thread_store,
        transcript_repo=comps.transcript_store,
        recovery_store=comps.recovery_store,
        model=model,
        executor=executor,
    )


def _conversation_model(comps, model):
    """生产组合形态：ConversationContextModel 每步从 Transcript owner 重建窗口。"""
    from Agent.runtime.session.conversation_context import (
        ConversationContextModel, ConversationContextPolicy,
    )
    return ConversationContextModel(
        model,
        thread_repo=comps.thread_store,
        transcript_repo=comps.transcript_store,
        summary_store=comps.conversation_summary_store,
        policy=ConversationContextPolicy(),
    )


def _run(coro):
    return asyncio.run(coro)


async def _wait_terminal(harness, run_id, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        snapshot = await harness.get_run(run_id)
        if snapshot.status in _TERMINAL:
            return snapshot
        if loop.time() > deadline:
            raise AssertionError(f"Run 未在 {timeout}s 内到达终态")
        await asyncio.sleep(0.02)


class TestMySqlContextCapabilityBinding:
    def test_persistent_run_model_receives_context_and_allowed_tools(
        self, comps, user_id, cleanup,
    ):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(ThreadMetadata(thread_id=tid, user_id=user_id))
        comps.transcript_store.append(TranscriptMessage(
            message_id=new_message_id(), thread_id=tid, sequence=1,
            role=MessageRole.USER, content="历史正文标记", run_id=None,
        ))

        captured = []
        model = FakeModel(
            [ModelResponse(content="完成", done=True, token_usage=1)],
            on_step=lambda r: captured.append(r),
        )
        # 生产组合：ConversationContextModel 负责每步窗口正文（初装配只保留
        # 引用声明，不在 PriorityContextAssembler 预渲染 Transcript）。
        harness = _harness(comps, _conversation_model(comps, model), ToolExecutor(
            [_echo_tool()], default_timeout_seconds=10))

        async def drive():
            handle = await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="当前问题", actor_user_id=user_id))
            return handle.run_id, await _wait_terminal(harness, handle.run_id)

        run_id, final = _run(drive())
        cleanup["runs"].append(run_id)
        assert final.status is RunStatus.COMPLETED, final
        assert captured, "模型未被调用"
        request = captured[0]
        assert request.context is not None, "持久化路径模型输入未经组装"
        assert request.context.thread_id == tid
        assert "当前问题" in request.context.ordered_text
        # 同 Thread 授权历史正文经 ConversationContextModel 进入模型输入
        assert "历史正文标记" in request.context.ordered_text
        assert request.allowed_tools == ("echo",)
        assert model.steps_taken == 1

    def test_assembler_failure_on_persistent_path_fails_run_safely(
        self, comps, user_id, cleanup,
    ):
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(ThreadMetadata(thread_id=tid, user_id=user_id))
        model = FakeModel([
            ModelResponse(content="不应到达", done=True, token_usage=1),
        ])
        harness = _harness(
            comps, model, ToolExecutor([], default_timeout_seconds=10),
            assembler=_BoomAssembler(),
        )

        async def drive():
            handle = await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="你好", actor_user_id=user_id))
            return handle.run_id, await _wait_terminal(harness, handle.run_id)

        run_id, final = _run(drive())
        cleanup["runs"].append(run_id)
        assert final.status is RunStatus.FAILED
        assert final.error_code is ErrorCode.VALIDATION_ERROR
        assert "组装失败" in final.error_message
        # 模型从未被调用（组装先于模型调用失败）。
        assert model.steps_taken == 0
        # 无部分 assistant 写入：Transcript 只有 user 消息。
        messages = comps.transcript_store.list_messages(tid)
        assert all(
            str(m.role.value).lower() != "assistant" for m in messages
        )

    def test_persistent_run_initial_assembler_reference_only_and_history_owner(
        self, comps, user_id, cleanup,
    ):
        """初始装配不预渲染历史正文；生产会话层从 MySQL Transcript owner 重建
        同 Thread 授权历史并隔离其他线程正文。"""
        tid = new_thread_id()
        cleanup["threads"].append(tid)
        comps.thread_store.create(ThreadMetadata(thread_id=tid, user_id=user_id))
        other_tid = new_thread_id()
        cleanup["threads"].append(other_tid)
        comps.thread_store.create(ThreadMetadata(thread_id=other_tid, user_id=user_id))
        in_texts = [f"历史正文-{i}" for i in range(7)]
        for seq, text in enumerate(in_texts, 1):
            comps.transcript_store.append(TranscriptMessage(
                message_id=new_message_id(), thread_id=tid, sequence=seq,
                role=MessageRole.USER, content=text, run_id=None,
            ))
        comps.transcript_store.append(TranscriptMessage(
            message_id=new_message_id(), thread_id=other_tid, sequence=1,
            role=MessageRole.USER, content="跨线程正文", run_id=None,
        ))

        # ① 仅默认初装配（无会话层）：历史正文不在模型中，只保留当前输入。
        captured = []
        raw_model = FakeModel(
            [ModelResponse(content="完成", done=True, token_usage=1)],
            on_step=lambda r: captured.append(r),
        )
        harness = _harness(comps, raw_model, ToolExecutor(
            [], default_timeout_seconds=10))

        async def drive_open():
            handle = await harness.start_run(StartRunCommand(
                thread_id=tid, user_input="当前问题", actor_user_id=user_id))
            return handle.run_id, await _wait_terminal(harness, handle.run_id)

        run_id, final = _run(drive_open())
        cleanup["runs"].append(run_id)
        assert final.status is RunStatus.COMPLETED, final
        assert captured and "当前问题" in captured[0].context.ordered_text
        for text in in_texts:
            assert text not in captured[0].context.ordered_text

        # ② 生产组合（ConversationContextModel）：同 Thread 历史进入模型输入，
        # 其他线程正文不进入。
        captured_owner = []
        owner_model = FakeModel(
            [ModelResponse(content="完成", done=True, token_usage=1)],
            on_step=lambda r: captured_owner.append(r),
        )
        owner_harness = _harness(comps, _conversation_model(comps, owner_model),
                                 ToolExecutor([], default_timeout_seconds=10))

        async def drive_owner():
            handle = await owner_harness.start_run(StartRunCommand(
                thread_id=tid, user_input="当前问题", actor_user_id=user_id))
            return handle.run_id, await _wait_terminal(owner_harness, handle.run_id)

        run_id, final = _run(drive_owner())
        cleanup["runs"].append(run_id)
        assert final.status is RunStatus.COMPLETED, final
        text = captured_owner[0].context.ordered_text
        assert "当前问题" in text
        for marker in in_texts:
            assert marker in text
        assert "跨线程正文" not in text
