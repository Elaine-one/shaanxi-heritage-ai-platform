# -*- coding: utf-8 -*-
"""最小协议与依赖注入容器测试（B01：protocols + memory_impl）。

覆盖：ToolDescriptor schema、CheckpointRecord、协议 structural typing、
HarnessDependencies 注入边界（require/describe）与两个内存替身行为；
以及 extras 的递归不可变边界（嵌套 dict/list/set/多层组合/拒绝策略）。
"""

import pytest

from Agent.core.contracts import (
    CheckpointRecord,
    EventType,
    HarnessDependencies,
    InMemoryCheckpointProvider,
    InMemoryRuntimeEventStore,
    RuntimeEvent,
    ToolDescriptor,
    for_testing,
    new_run_id,
    new_thread_id,
)
from Agent.core.contracts.protocols import freeze_immutable_value


class TestToolDescriptor:
    """工具描述符 schema（§7.2 的 B01 占位）。"""

    def test_valid_descriptor(self):
        desc = ToolDescriptor(
            name="maps_weather",
            description="天气查询",
            input_schema={"type": "object"},
            timeout_seconds=30,
        )
        assert desc.retryable is False
        assert desc.available is True

    def test_timeout_must_be_positive(self):
        with pytest.raises(Exception):
            ToolDescriptor(
                name="x", description="x",
                input_schema={"type": "object"}, timeout_seconds=0,
            )

    def test_frozen(self):
        desc = ToolDescriptor(
            name="x", description="x", input_schema={}, timeout_seconds=1,
        )
        with pytest.raises(Exception):
            desc.name = "y"


class TestProtocolConformance:
    """内存替身必须满足对应协议（structural typing）。"""

    def test_inmemory_store_satisfies_protocol(self):
        from Agent.core.contracts.protocols import RuntimeEventStore
        store = InMemoryRuntimeEventStore()
        assert isinstance(store, RuntimeEventStore)

    def test_inmemory_provider_satisfies_protocol(self):
        from Agent.core.contracts.protocols import CheckpointProvider
        provider = InMemoryCheckpointProvider()
        assert isinstance(provider, CheckpointProvider)


class TestCheckpointMemoryImpl:
    """内存 checkpoint：version 单调、最后写入为准、隔离。"""

    def test_save_and_load_latest(self):
        provider = InMemoryCheckpointProvider()
        thread_id = new_thread_id()
        first = provider.save(thread_id, {"messages": ["a"]})
        second = provider.save(thread_id, {"messages": ["a", "b"]})
        assert second.version != first.version, "version 必须可区分"
        latest = provider.load_latest(thread_id)
        assert latest.state == {"messages": ["a", "b"]}

    def test_load_unknown_thread_returns_none(self):
        provider = InMemoryCheckpointProvider()
        assert provider.load_latest(new_thread_id()) is None

    def test_record_shape(self):
        record = InMemoryCheckpointProvider().save(new_thread_id(), {"k": 1})
        assert isinstance(record, CheckpointRecord)
        assert record.thread_id and record.version.startswith("mem-")
        assert record.created_at.endswith("+00:00") or "T" in record.created_at


class TestHarnessDependencies:
    """显式依赖注入容器：不可变、按需 require、就绪描述。"""

    def test_describe_readiness(self):
        deps = HarnessDependencies(
            limits=for_testing(),
            event_store=InMemoryRuntimeEventStore(),
        )
        state = deps.describe()
        assert state["event_store"] is True
        assert state["tool_catalog"] is False
        assert state["checkpoint_provider"] is False

    def test_require_missing_dependency_fails(self):
        deps = HarnessDependencies(limits=for_testing())
        with pytest.raises(AttributeError, match="model_factory"):
            deps.require("model_factory")

    def test_require_present_dependency(self):
        store = InMemoryRuntimeEventStore()
        deps = HarnessDependencies(limits=for_testing(), event_store=store)
        assert deps.require("event_store") is store

    def test_container_frozen(self):
        deps = HarnessDependencies(limits=for_testing())
        with pytest.raises(Exception):
            deps.limits = for_testing()

    def test_store_roundtrip_through_container(self):
        """容器持有的 store 可直接用于事件落账（注入边界可用性）。"""
        store = InMemoryRuntimeEventStore()
        deps = HarnessDependencies(limits=for_testing(), event_store=store)
        run_id, thread_id = new_run_id(), new_thread_id()
        stored = deps.require("event_store").append(
            RuntimeEvent(run_id=run_id, thread_id=thread_id, type=EventType.STATUS)
        )
        assert stored.event_id == 1

    def test_field_reassignment_forbidden_for_every_field(self):
        """深层不可变 1/3：任何字段都不能重新赋值（FrozenInstanceError）。"""
        import dataclasses

        deps = HarnessDependencies(
            limits=for_testing(), extras={"k": "v"},
        )
        for f in dataclasses.fields(deps):
            with pytest.raises(dataclasses.FrozenInstanceError):
                setattr(deps, f.name, None)

    def test_extras_cannot_be_mutated_in_place(self):
        """深层不可变 2/3：extras 以只读映射公开，不能原地修改。"""
        deps = HarnessDependencies(limits=for_testing(), extras={"a": 1})
        with pytest.raises(TypeError):
            deps.extras["a"] = 2
        with pytest.raises(TypeError):
            deps.extras["b"] = 3
        assert deps.extras["a"] == 1 and "b" not in deps.extras

    def test_external_dict_mutation_does_not_leak(self):
        """深层不可变 3/3：构造后修改外部字典不影响容器内部值（防御性复制）。"""
        source: dict = {"a": 1}
        deps = HarnessDependencies(limits=for_testing(), extras=source)
        source["a"] = 999
        source["b"] = 2
        assert deps.extras["a"] == 1
        assert "b" not in deps.extras

    def test_extras_none_tolerated(self):
        """显式传 None 时按空映射处理，不抛构造错误。"""
        deps = HarnessDependencies(limits=for_testing(), extras=None)
        assert dict(deps.extras) == {}


class TestExtrasRecursiveImmutability:
    """extras 的递归不可变边界（修正：MappingProxyType 只冻结最外层）。

    每类嵌套结构都验证两个方向：
    a) 构造前传入对象的后续修改不泄漏进容器（防御性递归复制）；
    b) 通过 deps.extras 的任意层级修改容器内部值被拒绝（不可变表示）。
    """

    def test_nested_dict(self):
        """嵌套 dict：外部修改不泄漏，容器内部也不可写。"""
        source = {"nested": {"x": 1}}
        deps = HarnessDependencies(limits=for_testing(), extras=source)
        source["nested"]["x"] = 2          # 外部深层修改
        source["nested"]["y"] = 9
        assert deps.extras["nested"]["x"] == 1, "外部嵌套修改不得泄漏"
        assert "y" not in deps.extras["nested"]
        with pytest.raises(TypeError):      # 容器内部不可写
            deps.extras["nested"]["x"] = 3
        with pytest.raises(TypeError):      # 顶层键不可新增
            deps.extras["top"] = {}

    def test_nested_list(self):
        """嵌套 list：外部 append/元素修改不泄漏，容器内为 tuple。"""
        source = {"items": [1, 2, 3]}
        deps = HarnessDependencies(limits=for_testing(), extras=source)
        source["items"].append(4)
        source["items"][0] = 999
        assert deps.extras["items"] == (1, 2, 3), "容器内为不可变 tuple 且未受外部影响"
        with pytest.raises(TypeError):      # tuple 不支持元素赋值
            deps.extras["items"][0] = 5
        with pytest.raises((AttributeError, TypeError)):  # tuple 无 append 且不可变
            deps.extras["items"].append(5)  # type: ignore[attr-defined]

    def test_nested_set(self):
        """嵌套 set：外部修改不泄漏，容器内为 frozenset。"""
        source = {"tags": {"a", "b"}}
        deps = HarnessDependencies(limits=for_testing(), extras=source)
        source["tags"].add("c")
        frozen = deps.extras["tags"]
        assert frozen == frozenset({"a", "b"}), "容器内为不可变 frozenset 且未受外部影响"
        with pytest.raises(AttributeError):  # frozenset 无 add
            frozen.add("d")                  # type: ignore[attr-defined]

    def test_deeply_nested_combination(self):
        """多层嵌套组合（dict→list→dict→set）：双向均不可变。"""
        source = {
            "level1": {
                "level2": [
                    {"level3": {"s": {1, 2}}, "k": "v"},
                ],
            },
        }
        deps = HarnessDependencies(limits=for_testing(), extras=source)
        # 外部深层修改不泄漏
        source["level1"]["level2"][0]["level3"]["s"].add(99)
        source["level1"]["level2"][0]["k"] = "changed"
        deep = deps.extras["level1"]["level2"][0]["level3"]["s"]
        assert deep == frozenset({1, 2})
        assert deps.extras["level1"]["level2"][0]["k"] == "v"
        # 容器内各层级不可写
        with pytest.raises(TypeError):
            deps.extras["level1"]["level2"][0]["k"] = "x"      # mappingproxy
        with pytest.raises(TypeError):
            deps.extras["level1"]["level2"][0] = {}            # tuple
        with pytest.raises(AttributeError):
            deps.extras["level1"]["level2"][0]["level3"]["s"].add(3)

    def test_rejects_arbitrary_mutable_objects(self):
        """拒绝策略：自定义可变对象在构造时显式失败，不静默保留引用。"""
        class Custom:
            pass

        with pytest.raises(TypeError, match="不可安全冻结"):
            HarnessDependencies(limits=for_testing(), extras={"obj": Custom()})
        # 嵌套中的非法对象同样失败
        with pytest.raises(TypeError, match="不可安全冻结"):
            freeze_immutable_value({"deep": {"obj": Custom()}})

    def test_freeze_value_scalar_passthrough(self):
        """freeze_immutable_value：标量原样返回，容器按规则转换。"""
        assert freeze_immutable_value("text") == "text"
        assert freeze_immutable_value(42) == 42
        assert freeze_immutable_value(3.14) == 3.14
        assert freeze_immutable_value(None) is None
        assert freeze_immutable_value(b"bytes") == b"bytes"
        assert isinstance(freeze_immutable_value([1, [2, {3}]]), tuple)
        assert isinstance(freeze_immutable_value({"a": {"b": [1]}}),
                          type(freeze_immutable_value({})))
