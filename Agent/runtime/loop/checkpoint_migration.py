# -*- coding: utf-8 -*-
"""旧图 checkpoint → ``create_agent`` 图状态的迁移器（P0 报告条件 2）。

跨图 resume 是**静默 no-op**（P0-9 实测：同 thread_id 换图后新图看不到旧
interrupt 任务，``Command(resume)`` 不被消费、模型不被调用、返回 0 消息）。
因此旧现场必须先经本迁移器转换为新图状态，新门面才能接管 resume。

流程：

1. 用旧图（``build_loop_graph`` 编译产物，同一 checkpointer）读取旧现场——
   只有图级 ``aget_state`` 才能看到 tasks/interrupts（P0-2 实测）；
2. fail-closed 校验：未知键、阶段/归档协议版本、执行归属、历史完整性、
   waiting 现场的交互载荷——任何不合法一律 ``CHECKPOINT_FAILURE``，不猜测
   不伪造（正式规格「不得伪造历史」红线）；
3. 1:1 搬运执行键（``EXECUTION_STATE_KEYS``）+ 从 ``model_history`` 投影
   LC 结构视图（``project_messages_from_history``）+ 写迁移标记；
4. 经新图 ``aupdate_state`` 写入新格式 checkpoint。

**单向性（如实边界）**：langgraph interrupt 与图结构绑定，不跨图存活。
迁移写入新 checkpoint 后，旧图不再能恢复该 thread（旧 checkpoint 仍在
saver 历史里，但不再是最新版本）。waiting 现场的答案消费不经过
``Command(resume)``——新门面的模型前钩子直读 runtime context 里的答案
（与迁移现场和新现场同一消费路径）。部署排空（条件 2 的另一选项）仍是
回退手段。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from Agent.core.contracts import ErrorCode

from ..errors import HarnessRuntimeError
from ..execution_archive import ARCHIVE_VERSION
from ..stage_journal import STAGE_VERSION
from .agent_state import EXECUTION_STATE_KEYS, MIGRATION_VERSION, project_messages_from_history
from .graph_loop import LoopGraphState, interaction_from_value
from .model_history import history_from_state

__all__ = [
    "LEGACY_STATE_KEYS",
    "MigrationOutcome",
    "transform_legacy_values",
    "migrate_legacy_checkpoint",
]


#: 旧图 LoopGraphState 的键集（迁移校验的对照基线；动态取自旧 schema，
#: 不手工复制以免两处漂移）。
LEGACY_STATE_KEYS: frozenset[str] = frozenset(LoopGraphState.__annotations__)


@dataclass(frozen=True)
class MigrationOutcome:
    """一次迁移的结果（供门面路由 resume 方式与登记）。"""

    #: 写入新图的状态值（含 ``messages`` 投影与迁移标记）。
    values: dict[str, Any]
    #: 旧现场是否带未消费的交互挂起（新门面按此路由答案消费）。
    waiting: bool
    #: 现场类别：waiting（挂起）/ mid_run（节点间中断）/ settled（已终结）。
    kind: str
    #: 旧现场的下一个待执行节点名（mid_run 时用于恢复协议映射；其余 None）。
    legacy_next_node: str | None
    #: waiting 现场的交互载荷（已校验；其余 None）。
    interaction: dict[str, Any] | None


def _checkpoint_failure(message: str, **details: Any) -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=ErrorCode.CHECKPOINT_FAILURE,
        message=message,
        **({"details": details} if details else {}),
    )


def _validate_protocol_versions(old_values: Mapping[str, Any]) -> None:
    """阶段/归档协议版本校验（与旧图 recorded_stage/_require 同语义）。"""
    version = old_values.get("stage_journal_version")
    if version is not None and (type(version) is not int or version != STAGE_VERSION):
        raise _checkpoint_failure(
            "执行阶段协议版本不受支持，无法迁移现场",
            reason="unsupported_recovery_stage",
        )
    archive_version = old_values.get("execution_archive_version")
    if archive_version is not None and (
        type(archive_version) is not int or archive_version != ARCHIVE_VERSION
    ):
        raise _checkpoint_failure(
            "执行归档协议版本不受支持，无法迁移现场",
            reason="archive_invalid",
        )


def transform_legacy_values(
    old_values: Mapping[str, Any],
    *,
    waiting: bool,
    expected_scope: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """旧状态值 → 新图状态值（纯函数；fail-closed 校验在此收口）。

    - 未知键拒绝：LangGraph 会静默丢弃未声明键，静默丢=静默丢失现场语义，
      与 fail-closed 相悖；
    - ``execution_scope`` 必须存在且与期望归属一致（防跨 Run 接管）；
    - ``model_history`` 缺失的极旧现场按旧运行时同一投影规则物化
      （``history_from_state`` 的 legacy 投影，不推断不伪造更早消息）；
    - waiting 现场必须有合法交互载荷（经 ``interaction_from_value`` 校验）。
    """
    if not isinstance(old_values, Mapping) or not old_values:
        raise _checkpoint_failure("执行现场为空，无法迁移")
    unknown = set(old_values) - LEGACY_STATE_KEYS
    if unknown:
        raise _checkpoint_failure(
            "执行现场包含未知状态键，拒绝迁移（fail-closed）",
            unknown_keys=sorted(unknown),
        )
    saved_scope = old_values.get("execution_scope")
    if not isinstance(saved_scope, Mapping):
        raise _checkpoint_failure("执行现场缺少归属标记，无法迁移")
    if expected_scope is not None and dict(saved_scope) != dict(expected_scope):
        raise _checkpoint_failure("执行现场归属不匹配，拒绝迁移")
    _validate_protocol_versions(old_values)

    raw_history = old_values.get("model_history") if "model_history" in old_values else None
    if raw_history is None and "model_history" not in old_values:
        # 极旧现场（键缺失）：按旧运行时读路径物化 legacy 尾部（不伪造
        # 更早消息）。显式 None 视为非法格式（与旧运行时 history_from_state
        # 的"键存在即校验"一致）。
        from .graph_loop import _tool_call_from_dict, _tool_result_from_dict

        legacy_view = {
            key: value for key, value in old_values.items()
            if key != "model_history"
        }
        history = history_from_state(
            legacy_view,
            decode_call=_tool_call_from_dict,
            decode_result=_tool_result_from_dict,
        )
    else:
        if not isinstance(raw_history, list) or any(
            not isinstance(item, Mapping) for item in raw_history
        ):
            raise _checkpoint_failure("模型历史状态非法，拒绝迁移")
        history = [dict(item) for item in raw_history]
    if history:
        # 借 decode_history_messages 的权威校验（格式非法即抛 ValueError，
        # 转为 CHECKPOINT_FAILURE——迁移入口不做半校验）。
        try:
            project_messages_from_history(history)
        except (KeyError, TypeError, ValueError):
            raise _checkpoint_failure("模型历史格式非法，拒绝迁移") from None

    interaction_payload: dict[str, Any] | None = None
    if waiting:
        payload = old_values.get("interaction")
        if not isinstance(payload, Mapping):
            raise _checkpoint_failure(
                "挂起现场缺少交互载荷，无法迁移（checkpoint 与挂起状态不一致）"
            )
        try:
            # 复用旧图的还原校验：字段缺失/类型不对（KeyError/ValueError/
            # TypeError 裸露）与 Mapping 形态错误（HarnessRuntimeError）一律
            # 收口为 CHECKPOINT_FAILURE，不允许任何裸异常穿透迁移入口。
            interaction_from_value(dict(payload))
        except HarnessRuntimeError:
            raise
        except (KeyError, TypeError, ValueError):
            raise _checkpoint_failure(
                "交互现场格式非法，无法迁移（checkpoint 与挂起状态不一致）"
            ) from None
        interaction_payload = dict(payload)

    values: dict[str, Any] = {
        key: old_values[key] for key in EXECUTION_STATE_KEYS if key in old_values
    }
    values["model_history"] = history
    values["messages"] = project_messages_from_history(history)
    values["migration_version"] = MIGRATION_VERSION
    values["migration_kind"] = "waiting" if waiting else "carried"
    # 旧 mid-run 现场（模型已发出调用、工具轮未完成）：pending_calls 映射为
    # 新内核的 batch_plan（全部 scheduled）——旧图的 `snapshot.next ==
    # ("tool_step",)` 恢复位点在新图上不可见（旧 pending task 不跨图存活），
    # 新恢复协议以「batch_plan 在场」为工具轮恢复点（迁移后 next 指向
    # before_model，委托中间件按计划消费，call 级回执保证恰好一次）。
    pending_calls = old_values.get("pending_calls")
    if (not waiting and isinstance(pending_calls, list) and pending_calls):
        if not all(isinstance(call, Mapping) for call in pending_calls):
            raise _checkpoint_failure(
                "工具轮现场包含非映射调用条目，拒绝迁移（fail-closed）")
        plan: dict[str, Any] = {}
        projected_calls: list[dict[str, Any]] = []
        for call in pending_calls:
            call_id, name = call.get("tool_call_id"), call.get("name")
            if not call_id or not name:
                raise _checkpoint_failure(
                    "工具轮现场包含缺身份的调用，拒绝迁移（fail-closed）",
                    index=len(projected_calls),
                )
            if str(call_id) in plan:
                # 旧 tool_step 对重复调用标识同判（VALIDATION_ERROR 语义的
                # 迁移侧等价物）——静默折叠会丢现场。
                raise _checkpoint_failure(
                    "工具轮现场包含重复调用标识，拒绝迁移（fail-closed）",
                    tool_call_id=str(call_id),
                )
            entry = {"tool_call_id": str(call_id), "name": str(name),
                     "arguments": dict(call.get("arguments") or {})}
            plan[str(call_id)] = {"kind": "scheduled", "call": entry}
            projected_calls.append(entry)
        if plan:
            values["batch_plan"] = plan
            # 结构投影：旧图的中断模型步只落了 pending_calls（AIMessage 不
            # 在 checkpoint 里）；按真实调用数据重建结构视图，使恢复流程
            # 经 after_model 路由进入工具节点消费批计划。非伪造：调用身份
            # 与参数 1:1 来自旧现场。
            from langchain_core.messages import AIMessage

            continuation = old_values.get("pending_tool_continuation")
            projected = AIMessage(
                content=str(old_values.get("pending_tool_content") or ""),
                tool_calls=[{"name": entry["name"], "args": entry["arguments"],
                             "id": entry["tool_call_id"]}
                            for entry in projected_calls],
                # 结构投影标记：after_model 跳过正文再投影（旧 model_step 已
                # 投影过 pending_tool_content）；续传元数据 1:1 来自旧 state。
                response_metadata={
                    "heritage_projected": True,
                    **({"heritage_continuation": dict(continuation)}
                       if isinstance(continuation, Mapping) else {}),
                },
            )
            values["messages"] = list(values.get("messages") or []) + [projected]
    return values


async def migrate_legacy_checkpoint(
    *,
    legacy_graph: Any,
    new_graph: Any,
    run_id: str,
    thread_id: str,
    expected_scope: Mapping[str, Any] | None,
    config: Mapping[str, Any],
) -> MigrationOutcome:
    """读取旧现场 → 转换 → 写入新图（幂等：已迁移现场直接短路返回）。

    ``legacy_graph``：旧 ``build_loop_graph`` 编译产物（同一 checkpointer），
    只用于读取图级视图（tasks/interrupts）；``new_graph``：新执行图
    （``create_agent`` 产物，state_schema 为 ``AgentLoopState``）；
    ``config``：含 ``thread_id`` 的 LangGraph config（两图共用）。
    """
    # 幂等短路：新图视角已有迁移标记 → 本次（或先前）迁移已完成。
    try:
        current = await new_graph.aget_state(dict(config))
    except Exception as exc:  # noqa: BLE001 — 读失败必须 fail-closed
        raise _checkpoint_failure("执行现场不可读（checkpoint 存储失败）") from exc
    current_values = dict(getattr(current, "values", None) or {})
    if current_values.get("migration_version") is not None:
        interaction = current_values.get("interaction")
        return MigrationOutcome(
            values=current_values,
            waiting=isinstance(interaction, Mapping),
            kind=str(current_values.get("migration_kind") or "carried"),
            legacy_next_node=None,
            interaction=dict(interaction) if isinstance(interaction, Mapping) else None,
        )

    try:
        legacy_snapshot = await legacy_graph.aget_state(dict(config))
    except Exception as exc:  # noqa: BLE001
        raise _checkpoint_failure("旧执行现场不可读（checkpoint 存储失败）") from exc
    old_values = dict(getattr(legacy_snapshot, "values", None) or {})
    if not old_values:
        raise _checkpoint_failure("执行现场缺失，无法迁移")
    tasks = getattr(legacy_snapshot, "tasks", None) or ()
    waiting = any(getattr(t, "interrupts", None) for t in tasks)
    next_nodes = tuple(getattr(legacy_snapshot, "next", None) or ())
    if waiting:
        kind, legacy_next_node = "waiting", None
    elif next_nodes:
        kind, legacy_next_node = "mid_run", str(next_nodes[0])
    else:
        kind, legacy_next_node = "settled", None

    values = transform_legacy_values(
        old_values, waiting=waiting, expected_scope=expected_scope
    )
    try:
        # mid_run 现场（批计划已建）经 "model" 节点写入（两图通用名）：
        # 其路由读取最后一条消息的 tool_calls → 恢复流程进入工具节点消费
        # 批计划（生产图经 after_model 钩子路由；批执行由 call 级回执保证
        # 恰好一次）。
        as_node = "model" if values.get("batch_plan") else None
        await new_graph.aupdate_state(dict(config), values, as_node=as_node)
    except Exception as exc:  # noqa: BLE001 — 写失败必须 fail-closed
        raise _checkpoint_failure("迁移现场写入失败（新图状态写入异常）") from exc
    return MigrationOutcome(
        values=values,
        waiting=waiting,
        kind=kind,
        legacy_next_node=legacy_next_node,
        interaction=values.get("interaction") if isinstance(
            values.get("interaction"), Mapping) else None,
    )
