# -*- coding: utf-8 -*-
"""Transcript 内容解析边界（TranscriptContextResolver）反例测试。

B07-C4 修正批次：锁定 ``OwnerBoundTranscriptResolver`` 的 fail-closed
语义——同 Thread 同 owner 显式引用才可解析正文；跨 Thread/跨 owner/
伪造/不存在/重复/缺失/非法结构/仓储故障一律统一安全错误，不泄露
受保护 ID 或正文；唯一真相源仍是 TranscriptRepository。

B07-C4.1（2026-09-06）：读取范围反例——resolver 只经精确读取协议
（``get_messages_by_ids``）按显式引用 ID 集合取数，禁止按 Thread 全量
读取后内存过滤；输出顺序只由引用顺序决定。
"""

import inspect

import pytest

import Agent.context.transcript_resolver as transcript_resolver_module
from Agent.context.v1_context import PriorityContextAssembler
from Agent.core.contracts import (
    AssemblyBudget,
    ContextRequest,
    MessageReference,
    ThreadStatus,
    TranscriptResolutionError,
    new_message_id,
    new_thread_id,
)
from Agent.context.transcript_resolver import OwnerBoundTranscriptResolver
from Agent.threads.models import MessageRole, ThreadMetadata, TranscriptMessage

from _runtime_fakes import SeededTranscriptContext


def _boom_thread_repo():
    class _BoomThreadRepo:
        def get(self, thread_id):
            raise RuntimeError("thread repo 故障")

    return _BoomThreadRepo()


def _boom_transcript_repo():
    class _BoomTranscriptRepo:
        def get_messages_by_ids(self, thread_id, message_ids):
            raise RuntimeError("transcript repo 故障")

    return _BoomTranscriptRepo()


class TestResolverHappyPath:
    def test_resolves_explicit_refs_in_order_with_provenance(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        seeded.append("user", "第一句")
        seeded.append("assistant", "第二句")
        seeded.append("user", "第三句")
        resolved = seeded.resolver().resolve(
            thread_id=seeded.thread_id,
            actor_user_id=seeded.actor_user_id,
            references=[seeded.refs[2], seeded.refs[0]],  # 乱序显式引用
        )
        # 输出顺序与引用顺序一一对应（不是 transcript 顺序）
        assert [m.message_id for m in resolved] == [
            seeded.refs[2].message_id, seeded.refs[0].message_id,
        ]
        assert resolved[0].content == "第三句"
        assert resolved[0].role == "user"
        assert resolved[0].sequence == 3
        assert resolved[1].content == "第一句"
        assert resolved[1].sequence == 1

    def test_empty_refs_returns_empty_without_repo_access(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        seeded.append("user", "正文")
        # 仓储替换为爆炸替身：空 refs 不应触发任何读取
        resolver = OwnerBoundTranscriptResolver(
            thread_repo=_boom_thread_repo(),
            transcript_repo=_boom_transcript_repo(),
        )
        assert resolver.resolve(
            thread_id=seeded.thread_id,
            actor_user_id=seeded.actor_user_id,
            references=[],
        ) == []

    def test_only_requested_refs_are_projected(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        seeded.append("user", "窗口外消息")
        only = seeded.append("user", "窗口内消息")
        resolved = seeded.resolver().resolve(
            thread_id=seeded.thread_id,
            actor_user_id=seeded.actor_user_id,
            references=[only],
        )
        assert len(resolved) == 1
        assert resolved[0].content == "窗口内消息"
        assert "窗口外消息" not in resolved[0].content


class TestResolverFailClosed:
    """跨 Thread/跨 owner/伪造/缺失/重复/非法结构一律统一安全错误。"""

    def test_missing_actor_rejected(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        seeded.append("user", "正文")
        with pytest.raises(TranscriptResolutionError):
            OwnerBoundTranscriptResolver(
                thread_repo=seeded.thread_repo,
                transcript_repo=seeded.transcript_repo,
            ).resolve(
                thread_id=seeded.thread_id, actor_user_id="",
                references=seeded.refs,
            )

    def test_thread_missing_rejected(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        seeded.append("user", "正文")
        # 用另一个空仓储构造"Thread 不存在"
        other = SeededTranscriptContext(thread_id=new_thread_id())
        with pytest.raises(TranscriptResolutionError):
            OwnerBoundTranscriptResolver(
                thread_repo=other.thread_repo,
                transcript_repo=seeded.transcript_repo,
            ).resolve(
                thread_id=seeded.thread_id, actor_user_id="u1",
                references=seeded.refs,
            )

    def test_cross_owner_rejected(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        seeded.append("user", "机密正文")
        with pytest.raises(TranscriptResolutionError):
            OwnerBoundTranscriptResolver(
                thread_repo=seeded.thread_repo,
                transcript_repo=seeded.transcript_repo,
            ).resolve(
                thread_id=seeded.thread_id, actor_user_id="intruder",
                references=seeded.refs,
            )

    def test_deleted_thread_rejected(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        seeded.append("user", "已删除 Thread 的正文")
        metadata = seeded.thread_repo.get(seeded.thread_id)
        metadata.mark_deleted()
        seeded.thread_repo.update(metadata)
        with pytest.raises(TranscriptResolutionError):
            OwnerBoundTranscriptResolver(
                thread_repo=seeded.thread_repo,
                transcript_repo=seeded.transcript_repo,
            ).resolve(
                thread_id=seeded.thread_id,
                actor_user_id=seeded.actor_user_id,
                references=seeded.refs,
            )

    def test_cross_thread_reference_rejected(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        seeded.append("user", "正文")
        foreign = MessageReference(
            thread_id=new_thread_id(), message_id=new_message_id(),
        )
        with pytest.raises(TranscriptResolutionError):
            OwnerBoundTranscriptResolver(
                thread_repo=seeded.thread_repo,
                transcript_repo=seeded.transcript_repo,
            ).resolve(
                thread_id=seeded.thread_id,
                actor_user_id=seeded.actor_user_id,
                references=[foreign],
            )

    def test_duplicate_references_rejected(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        ref = seeded.append("user", "正文")
        with pytest.raises(TranscriptResolutionError):
            OwnerBoundTranscriptResolver(
                thread_repo=seeded.thread_repo,
                transcript_repo=seeded.transcript_repo,
            ).resolve(
                thread_id=seeded.thread_id,
                actor_user_id=seeded.actor_user_id,
                references=[ref, ref],
            )

    def test_forged_message_id_rejected(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        seeded.append("user", "正文")
        forged = MessageReference(
            thread_id=seeded.thread_id, message_id=new_message_id(),
        )
        with pytest.raises(TranscriptResolutionError):
            OwnerBoundTranscriptResolver(
                thread_repo=seeded.thread_repo,
                transcript_repo=seeded.transcript_repo,
            ).resolve(
                thread_id=seeded.thread_id,
                actor_user_id=seeded.actor_user_id,
                references=[forged],
            )

    def test_missing_message_after_partial_seed_rejected(self):
        """引用中混入不存在 ID 时整体 fail-closed（不部分成功）。"""
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        ref = seeded.append("user", "存在的正文")
        ghost = MessageReference(
            thread_id=seeded.thread_id, message_id=new_message_id(),
        )
        with pytest.raises(TranscriptResolutionError):
            OwnerBoundTranscriptResolver(
                thread_repo=seeded.thread_repo,
                transcript_repo=seeded.transcript_repo,
            ).resolve(
                thread_id=seeded.thread_id,
                actor_user_id=seeded.actor_user_id,
                references=[ref, ghost],
            )

    def test_thread_repo_failure_wrapped(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        seeded.append("user", "正文")
        with pytest.raises(TranscriptResolutionError):
            OwnerBoundTranscriptResolver(
                thread_repo=_boom_thread_repo(),
                transcript_repo=seeded.transcript_repo,
            ).resolve(
                thread_id=seeded.thread_id,
                actor_user_id=seeded.actor_user_id,
                references=seeded.refs,
            )

    def test_transcript_repo_failure_wrapped(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        seeded.append("user", "正文")
        with pytest.raises(TranscriptResolutionError):
            OwnerBoundTranscriptResolver(
                thread_repo=seeded.thread_repo,
                transcript_repo=_boom_transcript_repo(),
            ).resolve(
                thread_id=seeded.thread_id,
                actor_user_id=seeded.actor_user_id,
                references=seeded.refs,
            )

    def test_duplicate_message_ids_in_store_rejected(self):
        """仓储完整性破坏（同 Thread message_id 重复）fail-closed。"""
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        ref = seeded.append("user", "正文")
        # 直接以相同 message_id 再追加一条（绕过聚合校验的仓储级重复）
        seeded.transcript_repo.append(TranscriptMessage(
            message_id=ref.message_id,
            thread_id=seeded.thread_id,
            sequence=2,
            role=MessageRole.ASSISTANT,
            content="重复 ID 的第二条",
        ))
        with pytest.raises(TranscriptResolutionError):
            OwnerBoundTranscriptResolver(
                thread_repo=seeded.thread_repo,
                transcript_repo=seeded.transcript_repo,
            ).resolve(
                thread_id=seeded.thread_id,
                actor_user_id=seeded.actor_user_id,
                references=[ref],
            )

    def test_message_without_text_content_rejected(self):
        """仅结构化内容、无可投影正文的消息：fail-closed（不伪造文本）。"""
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        message = TranscriptMessage(
            message_id=new_message_id(),
            thread_id=seeded.thread_id,
            sequence=1,
            role=MessageRole.TOOL,
            content=None,
            structured_content={"result": "结构化结果"},
        )
        seeded.transcript_repo.append(message)
        ref = MessageReference(
            thread_id=seeded.thread_id, message_id=message.message_id,
        )
        with pytest.raises(TranscriptResolutionError):
            OwnerBoundTranscriptResolver(
                thread_repo=seeded.thread_repo,
                transcript_repo=seeded.transcript_repo,
            ).resolve(
                thread_id=seeded.thread_id,
                actor_user_id=seeded.actor_user_id,
                references=[ref],
            )


class TestResolverErrorHygiene:
    """安全错误不泄露受保护 message_id / 正文（B07-C3.3 脱敏原则）。"""

    def test_error_messages_do_not_leak_ids_or_content(self):
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        ref = seeded.append("user", "绝不外泄的机密正文")
        # 跨 owner
        with pytest.raises(TranscriptResolutionError) as exc:
            OwnerBoundTranscriptResolver(
                thread_repo=seeded.thread_repo,
                transcript_repo=seeded.transcript_repo,
            ).resolve(
                thread_id=seeded.thread_id, actor_user_id="intruder",
                references=seeded.refs,
            )
        assert ref.message_id not in str(exc.value)
        assert "绝不外泄的机密正文" not in str(exc.value)
        # 伪造 ID
        forged = MessageReference(
            thread_id=seeded.thread_id, message_id=new_message_id(),
        )
        with pytest.raises(TranscriptResolutionError) as exc:
            OwnerBoundTranscriptResolver(
                thread_repo=seeded.thread_repo,
                transcript_repo=seeded.transcript_repo,
            ).resolve(
                thread_id=seeded.thread_id,
                actor_user_id=seeded.actor_user_id,
                references=[forged],
            )
        assert forged.message_id not in str(exc.value)
        assert "绝不外泄的机密正文" not in str(exc.value)


class _ExactReadSpy:
    """精确读取探针：记录 ``get_messages_by_ids`` 实参；全量列表读取接口
    被触碰即失败（行为级证明 resolver 只走精确读取路径，B07-C4.1）。"""

    def __init__(self, repo):
        self._repo = repo
        self.calls: list[tuple[str, tuple[str, ...]]] = []

    def get_messages_by_ids(self, thread_id, message_ids):
        self.calls.append((thread_id, tuple(message_ids)))
        return self._repo.get_messages_by_ids(thread_id, message_ids)

    def list_messages(self, thread_id):  # pragma: no cover — 触发即失败
        raise AssertionError("resolver 不得调用按 Thread 全量列表读取接口")


class _ReversedExactRepo:
    """故意乱序返回精确读取结果的仓储替身（输出排序语义反例）。"""

    def __init__(self, repo):
        self._repo = repo

    def get_messages_by_ids(self, thread_id, message_ids):
        return list(reversed(
            list(self._repo.get_messages_by_ids(thread_id, message_ids))
        ))


class TestResolverExactRead:
    """B07-C4.1：读取范围 = 显式引用集合；输出顺序只由引用顺序决定。"""

    def test_source_has_no_full_list_read_path(self):
        """源码级直接检查：resolver 模块不再出现按 Thread 全量列表读取。"""
        source = inspect.getsource(transcript_resolver_module)
        assert "list_messages" not in source

    def test_owner_receives_only_reference_ids(self):
        """大量窗口外历史 + 少量引用：owner 精确读取请求与解析输出
        都只含显式引用集合。"""
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        for i in range(50):
            seeded.append("user", f"窗口外正文-{i:02d}")
        r1 = seeded.append("assistant", "窗口内正文-A")
        r2 = seeded.append("assistant", "窗口内正文-B")
        spy = _ExactReadSpy(seeded.transcript_repo)
        resolved = OwnerBoundTranscriptResolver(
            thread_repo=seeded.thread_repo, transcript_repo=spy,
        ).resolve(
            thread_id=seeded.thread_id,
            actor_user_id=seeded.actor_user_id,
            references=[r1, r2],
        )
        # owner 收到的唯一一次精确读取请求 = 去重后的引用 ID 集合（仅 2 个）
        assert spy.calls == [
            (seeded.thread_id, (r1.message_id, r2.message_id))
        ]
        # 输出只含请求正文与引用一一对应
        assert [m.message_id for m in resolved] == [
            r1.message_id, r2.message_id,
        ]
        assert [m.content for m in resolved] == ["窗口内正文-A", "窗口内正文-B"]

    def test_window_text_excludes_out_of_window_history(self):
        """模型输入只出现窗口内正文，窗口外正文绝不出现。"""
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        for i in range(50):
            seeded.append("user", f"窗口外正文-{i:02d}")
        r1 = seeded.append("assistant", "窗口内正文-A")
        r2 = seeded.append("user", "窗口内正文-B")
        out = PriorityContextAssembler(
            system_instruction="", transcript_resolver=seeded.resolver(),
        ).assemble(ContextRequest(
            thread_id=seeded.thread_id, user_input="当前问题",
            actor_user_id=seeded.actor_user_id,
            recent_window_refs=[r1, r2],
            budget=AssemblyBudget(total_tokens=100000, per_source_tokens={}),
        ))
        assert "窗口内正文-A" in out.ordered_text
        assert "窗口内正文-B" in out.ordered_text
        assert "窗口外正文-" not in out.ordered_text

    def test_output_order_follows_references_despite_repo_order(self):
        """仓储故意乱序返回时，resolver 仍按引用顺序输出（不依赖仓储序）。"""
        seeded = SeededTranscriptContext(thread_id=new_thread_id())
        r1 = seeded.append("user", "第一句")
        r2 = seeded.append("assistant", "第二句")
        r3 = seeded.append("user", "第三句")
        resolved = OwnerBoundTranscriptResolver(
            thread_repo=seeded.thread_repo,
            transcript_repo=_ReversedExactRepo(seeded.transcript_repo),
        ).resolve(
            thread_id=seeded.thread_id,
            actor_user_id=seeded.actor_user_id,
            references=[r3, r1],
        )
        assert [m.message_id for m in resolved] == [
            r3.message_id, r1.message_id,
        ]
        assert [m.content for m in resolved] == ["第三句", "第一句"]
