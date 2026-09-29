# -*- coding: utf-8 -*-
"""Thread / Transcript 领域契约测试（正式规格 §3.1 / 决策 D-16）。

验证：Thread metadata 与 Transcript 消息 schema；sequence 严格递增；
Thread 隔离；append-only 无损；Transcript 与 Recovery State 各自唯一 owner。
"""

import pytest
from pydantic import ValidationError

from Agent.core.contracts import ThreadStatus, new_message_id, new_thread_id, utc_now
from Agent.threads import (
    InMemoryThreadRepository,
    InMemoryTranscriptRepository,
    MessageRole,
    ThreadMetadata,
    ThreadTranscript,
    TranscriptMessage,
)


class TestThreadMetadataSchema:
    """§3.1 Thread metadata 字段与约束。"""

    def test_minimal_metadata(self):
        meta = ThreadMetadata(thread_id=new_thread_id(), user_id="u1")
        assert meta.status is ThreadStatus.ACTIVE
        assert meta.deleted_at is None
        assert meta.created_at.tzinfo is not None

    def test_extra_field_rejected(self):
        with pytest.raises(ValidationError):
            ThreadMetadata(
                thread_id=new_thread_id(), user_id="u1",
                # §3.1 明确禁止保存可变 Transcript 副本
                transcript_copy=[],
            )

    def test_mark_deleted(self):
        meta = ThreadMetadata(thread_id=new_thread_id(), user_id="u1")
        meta.mark_deleted()
        assert meta.status is ThreadStatus.DELETED
        assert meta.deleted_at is not None

    def test_naive_timestamp_rejected(self):
        from datetime import datetime
        with pytest.raises(ValidationError):
            ThreadMetadata(
                thread_id=new_thread_id(), user_id="u1",
                created_at=datetime(2026, 1, 1),
            )


class TestTranscriptMessageSchema:
    """§3.1 Transcript 消息字段与约束。"""

    def _message(self, **overrides):
        base = dict(
            message_id=new_message_id(),
            thread_id=new_thread_id(),
            sequence=1,
            role=MessageRole.USER,
            content="你好",
        )
        base.update(overrides)
        return TranscriptMessage(**base)

    def test_minimal_message(self):
        msg = self._message()
        assert msg.role is MessageRole.USER
        assert msg.run_id is None
        assert msg.provenance is None

    def test_structured_content_without_text(self):
        msg = self._message(content=None, structured_content={"tool": "x", "result": "y"})
        assert msg.structured_content == {"tool": "x", "result": "y"}

    def test_both_content_missing_rejected(self):
        with pytest.raises(ValidationError):
            self._message(content=None, structured_content=None)

    def test_frozen_and_no_extra(self):
        msg = self._message()
        with pytest.raises(ValidationError):
            msg.sequence = 99
        with pytest.raises(ValidationError):
            TranscriptMessage(**self._message().model_dump(), bogus=1)


class TestTranscriptMessageNestedImmutability:
    """structured_content / provenance 的递归不可变（B02 核验修正）。

    每个结构验证两个方向：构造前外部修改不泄漏；通过消息对象任意层级
    修改被拒绝。复用 B01 freeze_immutable_value 规则。
    """

    def test_nested_dict_bidirectional(self):
        source = {"result": {"x": 1}}
        msg = TranscriptMessage(
            message_id=new_message_id(), thread_id=new_thread_id(),
            sequence=1, role=MessageRole.USER,
            structured_content=source,
        )
        source["result"]["x"] = 2          # 外部修改不泄漏
        source["extra"] = 9
        assert msg.structured_content["result"]["x"] == 1
        assert "extra" not in msg.structured_content
        with pytest.raises(TypeError):      # 内部不可写
            msg.structured_content["result"]["x"] = 3

    def test_nested_list_and_set(self):
        source = {"items": [1, 2], "tags": {"a"}}
        msg = TranscriptMessage(
            message_id=new_message_id(), thread_id=new_thread_id(),
            sequence=1, role=MessageRole.USER,
            structured_content=source,
        )
        source["items"].append(3)
        source["tags"].add("b")
        assert msg.structured_content["items"] == (1, 2)
        assert msg.structured_content["tags"] == frozenset({"a"})
        with pytest.raises(TypeError):
            msg.structured_content["items"][0] = 9
        with pytest.raises(AttributeError):
            msg.structured_content["tags"].add("c")  # type: ignore[attr-defined]

    def test_provenance_immutable(self):
        source = {"evidence": {"seq": 1}}
        msg = TranscriptMessage(
            message_id=new_message_id(), thread_id=new_thread_id(),
            sequence=1, role=MessageRole.USER, content="x",
            provenance=source,
        )
        source["evidence"]["seq"] = 999     # 外部不泄漏
        assert msg.provenance["evidence"]["seq"] == 1
        with pytest.raises(TypeError):      # 内部不可写
            msg.provenance["evidence"]["seq"] = 2

    def test_rejects_custom_mutable_objects(self):
        class Custom:
            pass

        with pytest.raises(TypeError, match="不可安全冻结"):
            TranscriptMessage(
                message_id=new_message_id(), thread_id=new_thread_id(),
                sequence=1, role=MessageRole.USER, content="x",
                structured_content={"obj": Custom()},
            )

    def test_model_dump_json_roundtrip(self):
        msg = TranscriptMessage(
            message_id=new_message_id(), thread_id=new_thread_id(),
            sequence=1, role=MessageRole.USER,
            structured_content={"result": {"x": 1}, "items": [1, 2]},
            provenance={"source": "import"},
        )
        dumped = msg.model_dump(mode="json")
        assert dumped["structured_content"] == {"result": {"x": 1}, "items": [1, 2]}
        assert dumped["provenance"] == {"source": "import"}
        # roundtrip 重建后仍不可写
        rebuilt = TranscriptMessage.model_validate(dumped)
        with pytest.raises(TypeError):
            rebuilt.structured_content["result"]["x"] = 5

    def test_aggregate_get_all_returns_immutable_messages(self):
        """通过 ThreadTranscript.get_all() 取到已追加消息后，不能篡改其嵌套内容。"""
        tid = new_thread_id()
        agg = ThreadTranscript(thread_id=tid)
        agg.append(TranscriptMessage(
            message_id=new_message_id(), thread_id=tid, sequence=1,
            role=MessageRole.USER, content="你好",
            structured_content={"plan": {"days": 3}},
        ))
        fetched = agg.get_all()[0]
        with pytest.raises(TypeError):
            fetched.structured_content["plan"]["days"] = 5
        assert agg.get_all()[0].structured_content["plan"]["days"] == 3


class TestThreadTranscript:
    """append-only、sequence 严格递增、按序返回。"""

    def _aggregate(self, thread_id):
        return ThreadTranscript(thread_id=thread_id)

    def test_append_enforces_strict_increasing_sequence(self):
        tid = new_thread_id()
        agg = self._aggregate(tid)
        agg.append(TranscriptMessage(
            message_id=new_message_id(), thread_id=tid, sequence=1,
            role=MessageRole.USER, content="a"))
        agg.append(TranscriptMessage(
            message_id=new_message_id(), thread_id=tid, sequence=2,
            role=MessageRole.ASSISTANT, content="b"))
        assert [m.sequence for m in agg.get_all()] == [1, 2]

    def test_append_rejects_gap(self):
        tid = new_thread_id()
        agg = self._aggregate(tid)
        with pytest.raises(ValueError, match="严格递增"):
            agg.append(TranscriptMessage(
                message_id=new_message_id(), thread_id=tid, sequence=2,
                role=MessageRole.USER, content="gap"))

    def test_append_rejects_duplicate_thread_id(self):
        tid = new_thread_id()
        agg = self._aggregate(tid)
        with pytest.raises(ValueError, match="thread_id"):
            agg.append(TranscriptMessage(
                message_id=new_message_id(), thread_id=new_thread_id(),
                sequence=1, role=MessageRole.USER, content="x"))

    def test_constructor_normalizes_unsorted_messages(self):
        """乱序输入在构造时按 sequence 规范化排序，最终仍严格递增。"""
        tid = new_thread_id()
        agg = ThreadTranscript(thread_id=tid, messages=[
            TranscriptMessage(message_id=new_message_id(), thread_id=tid,
                              sequence=2, role=MessageRole.USER, content="b"),
            TranscriptMessage(message_id=new_message_id(), thread_id=tid,
                              sequence=1, role=MessageRole.USER, content="a"),
        ])
        assert [m.sequence for m in agg.get_all()] == [1, 2]

    def test_constructor_rejects_duplicate_sequence(self):
        """重复 sequence 无法规范化，必须拒绝。"""
        tid = new_thread_id()
        with pytest.raises(ValueError, match="严格递增"):
            ThreadTranscript(thread_id=tid, messages=[
                TranscriptMessage(message_id=new_message_id(), thread_id=tid,
                                  sequence=1, role=MessageRole.USER, content="a"),
                TranscriptMessage(message_id=new_message_id(), thread_id=tid,
                                  sequence=1, role=MessageRole.USER, content="a2"),
            ])

    def test_to_dict_is_json_safe(self):
        tid = new_thread_id()
        agg = self._aggregate(tid)
        agg.append(TranscriptMessage(
            message_id=new_message_id(), thread_id=tid, sequence=1,
            role=MessageRole.USER, content="你好"))
        dumped = agg.to_dict()
        assert dumped["thread_id"] == tid
        assert dumped["messages"][0]["role"] == "user"
        assert dumped["messages"][0]["sequence"] == 1


class TestTranscriptIsolation:
    """Transcript 与 Thread 仓储：按 Thread 隔离、append-only。"""

    def test_repository_sequence_is_per_thread(self):
        repo = InMemoryTranscriptRepository()
        t1, t2 = new_thread_id(), new_thread_id()
        repo.append(TranscriptMessage(
            message_id=new_message_id(), thread_id=t1, sequence=1,
            role=MessageRole.USER, content="t1-1"))
        repo.append(TranscriptMessage(
            message_id=new_message_id(), thread_id=t2, sequence=1,
            role=MessageRole.USER, content="t2-1"))
        repo.append(TranscriptMessage(
            message_id=new_message_id(), thread_id=t1, sequence=2,
            role=MessageRole.ASSISTANT, content="t1-2"))
        assert [m.sequence for m in repo.list_messages(t1)] == [1, 2]
        assert [m.sequence for m in repo.list_messages(t2)] == [1]
        # 不同 Thread 不相互读取
        assert repo.get_thread(t1).get_all()[1].content == "t1-2"
        assert repo.get_thread(t2).get_all()[0].content == "t2-1"

    def test_unknown_thread_returns_none(self):
        repo = InMemoryTranscriptRepository()
        assert repo.get_thread(new_thread_id()) is None

    def test_get_messages_by_ids_exact_semantics(self):
        """B07-C4.1 精确读取：只返回显式 ID 集合命中项（sequence 升序）。

        协议语义（TranscriptRepository.get_messages_by_ids）：未请求的
        消息不返回、跨 Thread ID 不可达、重复 ID 幂等、空集合直接空序列、
        注入形态字符串按普通值处理不返回额外数据。
        """
        repo = InMemoryTranscriptRepository()
        t1, t2 = new_thread_id(), new_thread_id()
        ids: dict[str, list[str]] = {}
        for tid in (t1, t2):
            ids[tid] = [
                repo.append(TranscriptMessage(
                    message_id=new_message_id(), thread_id=tid,
                    sequence=seq, role=MessageRole.USER,
                    content=f"{tid[-6:]}-{seq}")).message_id
                for seq in (1, 2, 3)
            ]
        # 乱序请求 → 返回按 sequence 升序；未请求消息不返回
        picked = repo.get_messages_by_ids(t1, [ids[t1][2], ids[t1][0]])
        assert [m.message_id for m in picked] == [ids[t1][0], ids[t1][2]]
        # 缺失 ID 静默缺席；跨 Thread ID 不可达
        assert repo.get_messages_by_ids(t1, [new_message_id()]) == []
        assert repo.get_messages_by_ids(t1, [ids[t2][0]]) == []
        # 重复 ID 集合语义幂等（至多一次）
        dup = repo.get_messages_by_ids(t1, [ids[t1][0], ids[t1][0]])
        assert [m.message_id for m in dup] == [ids[t1][0]]
        # 空 ID 集合直接返回空序列
        assert repo.get_messages_by_ids(t1, []) == []
        # 注入形态字符串按普通值处理（无匹配，不返回额外数据）
        assert repo.get_messages_by_ids(t1, ["1' OR '1'='1"]) == []

    def test_thread_repository_user_isolation(self):
        repo = InMemoryThreadRepository()
        u1_t = ThreadMetadata(thread_id=new_thread_id(), user_id="u1")
        u2_t = ThreadMetadata(thread_id=new_thread_id(), user_id="u2")
        repo.create(u1_t)
        repo.create(u2_t)
        assert {m.thread_id for m in repo.list_by_user("u1")} == {u1_t.thread_id}

    def test_thread_repository_rejects_duplicate(self):
        repo = InMemoryThreadRepository()
        tid = new_thread_id()
        repo.create(ThreadMetadata(thread_id=tid, user_id="u1"))
        with pytest.raises(ValueError, match="已存在"):
            repo.create(ThreadMetadata(thread_id=tid, user_id="u2"))


class _ObservableMessage:
    """可观测消息替身（duck-typing 毒药）：任何领域属性读取、相等比较、
    哈希都记录到 ``touches``——运行时证明精确读取没有触碰窗口外对象，
    不以"未返回"冒充"未被读取/遍历"（B07-C4.2）。"""

    _WATCHED = frozenset({
        "message_id", "thread_id", "sequence", "role", "content",
        "run_id", "structured_content", "provenance", "created_at",
    })

    def __init__(self, *, thread_id, message_id, sequence, content):
        object.__setattr__(self, "touches", [])
        self.message_id = message_id
        self.thread_id = thread_id
        self.sequence = sequence
        self.role = "user"
        self.content = content
        self.run_id = None
        self.structured_content = None
        self.provenance = None
        self.created_at = None

    def __getattribute__(self, name):
        if name in _ObservableMessage._WATCHED:
            object.__getattribute__(self, "touches").append(("read", name))
        return object.__getattribute__(self, name)

    def __eq__(self, other):
        self.touches.append(("eq", type(other).__name__))
        return NotImplemented

    def __hash__(self):
        self.touches.append(("hash",))
        return object.__hash__(self)


class _SlotSpyIndex(dict):
    """精确索引槽位探针（白盒）：记录显式取值键与任何迭代尝试——迭代
    索引即扫描窗口外槽位，计数必须为 0（B07-C4.2）。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.get_keys: list = []
        self.iter_count = 0

    def get(self, key, default=None):
        self.get_keys.append(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.get_keys.append(key)
        return super().__getitem__(key)

    def __iter__(self):
        self.iter_count += 1
        return super().__iter__()

    def keys(self):
        self.iter_count += 1
        return super().keys()

    def values(self):
        self.iter_count += 1
        return super().values()

    def items(self):
        self.iter_count += 1
        return super().items()


class _UnorderedSeqRepo(InMemoryTranscriptRepository):
    """白盒测试替身：绕过 append 的 sequence 校验注入乱序存储，锁定
    ``get_messages_by_ids`` 自身"按 sequence 升序输出"的责任（不依赖
    append 顺序巧合）。与父类存储/索引结构同步维护。"""

    def append_unchecked(self, message: TranscriptMessage) -> None:
        with self._lock:
            self._by_thread.setdefault(message.thread_id, []).append(message)
            self._by_id.setdefault(message.thread_id, {}).setdefault(
                message.message_id, []
            ).append(message)


class TestTranscriptExactReadNoScan:
    """B07-C4.2：精确读取的"不扫描"边界（毒药对象 + 索引槽探针，运行时
    行为级证明；不使用源码字符串 grep 替代行为测试）。"""

    def test_get_messages_by_ids_never_touches_out_of_window_messages(self):
        """长历史 Thread：仅请求槽被访问；窗口外对象零读取/比较/排序/
        迭代触碰；空集合不触碰任何索引槽。"""
        repo = InMemoryTranscriptRepository()
        tid = new_thread_id()
        for i in range(50):  # 长历史窗口外（普通真消息）
            repo.append(TranscriptMessage(
                message_id=new_message_id(), thread_id=tid,
                sequence=i + 1, role=MessageRole.USER,
                content=f"窗口外正文-{i:02d}",
            ))
        poison_a = _ObservableMessage(
            thread_id=tid, message_id=new_message_id(),
            sequence=51, content="毒药窗口外-A")
        poison_b = _ObservableMessage(
            thread_id=tid, message_id=new_message_id(),
            sequence=52, content="毒药窗口外-B")
        repo.append(poison_a)
        repo.append(poison_b)
        in_a = _ObservableMessage(
            thread_id=tid, message_id=new_message_id(),
            sequence=53, content="窗口内正文-A")
        in_b = _ObservableMessage(
            thread_id=tid, message_id=new_message_id(),
            sequence=54, content="窗口内正文-B")
        repo.append(in_a)
        repo.append(in_b)
        # append 期的构造/校验触碰清零，只统计精确读取调用期
        poison_a.touches.clear()
        poison_b.touches.clear()
        in_a.touches.clear()
        in_b.touches.clear()
        # 白盒：把该 Thread 的精确索引替换为槽位探针（锁定访问路径）
        spy = _SlotSpyIndex(repo._by_id[tid])
        repo._by_id[tid] = spy

        # 请求 ID 先取值（测试自身的属性读取不计时），再清零计数——
        # 之后 touches 只统计仓储精确读取调用期的触碰。
        requested_ids = [in_b.message_id, in_a.message_id]  # 乱序请求
        in_a.touches.clear()
        in_b.touches.clear()
        picked = repo.get_messages_by_ids(tid, requested_ids)

        # 窗口内替身在仓储调用期只被排序读取 sequence（无成员测试/全量
        # 过滤触碰）；必须在下方读取 picked 内容之前断言（避免测试自身
        # 的属性读取计入）。
        assert set(in_a.touches) == {("read", "sequence")}
        assert set(in_b.touches) == {("read", "sequence")}
        # c. 返回内容只含请求 ID，且按 sequence 升序
        assert [m.message_id for m in picked] == [
            in_a.message_id, in_b.message_id,
        ]
        assert [m.content for m in picked] == ["窗口内正文-A", "窗口内正文-B"]
        # b. 窗口外毒药零触碰（无读取/比较/哈希副作用）
        assert poison_a.touches == []
        assert poison_b.touches == []
        # a. 仅显式请求的索引槽被访问（按请求序）；索引从未被迭代
        assert spy.get_keys == [in_b.message_id, in_a.message_id]
        assert spy.iter_count == 0
        # d. 空集合：不触碰任何索引槽与任何消息对象
        before = list(spy.get_keys)
        assert repo.get_messages_by_ids(tid, []) == []
        assert spy.get_keys == before
        assert poison_a.touches == []
        assert poison_b.touches == []
        # 未知 Thread：同样不触碰任何消息对象
        foreign_request = [in_a.message_id]
        snapshot = list(in_a.touches)
        assert repo.get_messages_by_ids(new_thread_id(), foreign_request) == []
        assert in_a.touches == snapshot
        assert spy.get_keys == before

    def test_get_messages_by_ids_preserves_duplicate_store_ids(self):
        """同 Thread 重复 message_id：仓储返回全部冲突记录（不掩盖、不
        用单值覆盖伪装正常），完整性判定由 resolver fail-closed 承担
        （端到端反例见 test_transcript_resolver 的 store 重复用例）。"""
        repo = InMemoryTranscriptRepository()
        tid = new_thread_id()
        dup_id = new_message_id()
        first = repo.append(TranscriptMessage(
            message_id=dup_id, thread_id=tid, sequence=1,
            role=MessageRole.USER, content="重复记录一"))
        second = repo.append(TranscriptMessage(
            message_id=dup_id, thread_id=tid, sequence=2,
            role=MessageRole.ASSISTANT, content="重复记录二"))
        third = repo.append(TranscriptMessage(
            message_id=new_message_id(), thread_id=tid, sequence=3,
            role=MessageRole.USER, content="无关消息"))
        picked = repo.get_messages_by_ids(tid, [dup_id])
        assert picked[0] is first
        assert picked[1] is second
        assert [m.content for m in picked] == ["重复记录一", "重复记录二"]
        # 无关消息不返回；重复请求 ID 幂等（至多一次/条）
        assert repo.get_messages_by_ids(tid, [third.message_id]) == [third]
        assert [m.message_id for m in repo.get_messages_by_ids(
            tid, [dup_id, dup_id])] == [dup_id, dup_id]

    def test_get_messages_by_ids_sorts_by_sequence_even_when_stored_unsorted(self):
        """存储内 sequence 乱序（白盒注入）时，输出仍按 sequence 升序。"""
        repo = _UnorderedSeqRepo()
        tid = new_thread_id()
        messages = [
            TranscriptMessage(
                message_id=new_message_id(), thread_id=tid, sequence=seq,
                role=MessageRole.USER, content=f"乱序-{seq}")
            for seq in (3, 1, 2)
        ]
        for message in messages:
            repo.append_unchecked(message)
        picked = repo.get_messages_by_ids(
            tid, [m.message_id for m in messages])
        assert [m.sequence for m in picked] == [1, 2, 3]
        assert [m.content for m in picked] == ["乱序-1", "乱序-2", "乱序-3"]
