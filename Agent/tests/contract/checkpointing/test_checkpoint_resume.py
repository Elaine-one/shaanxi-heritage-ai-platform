# -*- coding: utf-8 -*-
"""执行现场 checkpoint 后端契约（durable interrupt 恢复）。

固化：现场后端选型与打开（内存 / SQLite 文件）、Run 级现场唯一键、现场
跨「连接关闭 + 新事件循环 + 新图实例」仍可恢复（durable 的核心证据），
以及现场缺失/不可打开一律 fail-closed（不静默退化为「重新驱动一轮」）。
使用确定性 fake model，绝不调用真实模型或外部服务。
"""

from __future__ import annotations

import asyncio

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from Agent.core.contracts import (
    ErrorCode,
    InMemoryRuntimeEventStore,
    RunStatus,
    for_testing,
)
from Agent.runtime import (
    ControlledLoop,
    HarnessRuntimeError,
    ModelResponse,
    RuntimeEventProjector,
    ToolExecutor,
)
from Agent.runtime.checkpointing.checkpoint import (
    CHECKPOINT_DB_ENV,
    checkpoint_thread_id,
    open_sqlite_checkpointer,
    resolve_checkpoint_db,
)

from Agent.tests.contract._runtime_fakes import FakeModel

RUN_ID = "run-ckpt-1"
THREAD_ID = "thread-ckpt-1"


def _make_loop(model, checkpointer):
    executor = ToolExecutor([], default_timeout_seconds=10)
    return ControlledLoop(
        model=model,
        executor=executor,
        projector=RuntimeEventProjector(InMemoryRuntimeEventStore()),
        limits=for_testing(),
        is_cancelled=lambda: False,
        checkpointer=checkpointer,
    )


def _suspending_script():
    return [
        ModelResponse(
            request_interaction=True,
            interaction_prompt="出发地？",
            interaction_options=["西安", "其他"],
            token_usage=2,
        ),
        ModelResponse(content="已按西安安排", done=True, token_usage=3),
    ]


class TestBackendSelection:
    def test_resolve_checkpoint_db(self):
        assert resolve_checkpoint_db({}) is None
        assert resolve_checkpoint_db({CHECKPOINT_DB_ENV: "   "}) is None
        assert (
            resolve_checkpoint_db({CHECKPOINT_DB_ENV: " /tmp/ckpt.db "})
            == "/tmp/ckpt.db"
        )

    def test_thread_id_is_run_scoped(self):
        assert checkpoint_thread_id("r1") == "ckpt:r1"
        assert checkpoint_thread_id("r1") != checkpoint_thread_id("r2")

    def test_unopenable_db_fails_closed(self, tmp_path):
        """文件不可打开：向上抛错，绝不静默退化为内存现场。"""
        missing_dir = tmp_path / "no-such-dir" / "ckpt.db"
        with pytest.raises(Exception):
            asyncio.run(open_sqlite_checkpointer(str(missing_dir)))


class TestMemoryBackendResume:
    def test_resume_from_shared_inmemory_saver(self):
        saver = InMemorySaver()
        first = asyncio.run(
            _make_loop(FakeModel(_suspending_script()), saver).run(
                run_id=RUN_ID, thread_id=THREAD_ID, user_input="帮我规划"
            )
        )
        assert first.status is RunStatus.WAITING_FOR_USER
        # 新图实例（同 saver）：模拟同进程内重建执行栈后恢复。
        second = asyncio.run(
            _make_loop(
                FakeModel([ModelResponse(content="已按西安安排", done=True)]), saver
            ).run(
                run_id=RUN_ID, thread_id=THREAD_ID, user_input="", resume_answer="西安"
            )
        )
        assert second.status is RunStatus.COMPLETED
        assert second.content == "已按西安安排"


class TestSqliteBackendDurability:
    def test_resume_after_reopen_and_new_event_loop(self, tmp_path):
        """核心证据：挂起现场落 SQLite 文件；连接关闭、事件循环重建后，

 新 saver 实例 + 新图实例仍能从挂起点恢复同一轮执行（挂起前的模型
 步不重放）。
 """
        db_path = str(tmp_path / "checkpoint.db")

        async def _first_leg():
            conn, saver = await _open(db_path)
            try:
                loop = _make_loop(FakeModel(_suspending_script()), saver)
                return await loop.run(
                    run_id=RUN_ID, thread_id=THREAD_ID, user_input="帮我规划"
                )
            finally:
                await conn.close()

        first = asyncio.run(_first_leg())
        assert first.status is RunStatus.WAITING_FOR_USER
        assert first.interaction.prompt == "出发地？"

        async def _second_leg():
            conn, saver = await _open(db_path)
            try:
                model = FakeModel(
                    [ModelResponse(content="已按西安安排", done=True, token_usage=3)]
                )
                loop = _make_loop(model, saver)
                result = await loop.run(
                    run_id=RUN_ID, thread_id=THREAD_ID, user_input="",
                    resume_answer="西安",
                )
                return result, model
            finally:
                await conn.close()

        second, model = asyncio.run(_second_leg())
        assert second.status is RunStatus.COMPLETED
        assert second.content == "已按西安安排"
        assert model.steps_taken == 1  # 只跑恢复后的那一步

    def test_missing_site_in_db_fails_closed(self, tmp_path):
        db_path = str(tmp_path / "empty.db")

        async def _resume_on_empty_db():
            conn, saver = await _open(db_path)
            try:
                loop = _make_loop(
                    FakeModel([ModelResponse(content="x", done=True)]), saver
                )
                return await loop.run(
                    run_id=RUN_ID, thread_id=THREAD_ID, user_input="",
                    resume_answer="西安",
                )
            finally:
                await conn.close()

        with pytest.raises(HarnessRuntimeError) as exc:
            asyncio.run(_resume_on_empty_db())
        assert exc.value.code is ErrorCode.CHECKPOINT_FAILURE


async def _open(db_path: str):
    """打开 SQLite 现场并返回（连接, saver）：连接由用例显式关闭。"""
    import aiosqlite

    saver = await open_sqlite_checkpointer(db_path)
    conn = saver.conn
    assert isinstance(conn, aiosqlite.Connection)
    return conn, saver
