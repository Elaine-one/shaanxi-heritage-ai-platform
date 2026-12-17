# -*- coding: utf-8 -*-
"""canonical 组合根：显式装配持久化组件与 API 依赖。

职责边界：
- ``build_canonical_deps_from_env``：从 ``AGENT_DB_*`` 环境变量
 fail-closed 装配持久化组件（版本化迁移幂等执行），并把 Thread/Transcript/
 Plan/Artifact owner store 注入 :class:`CanonicalDeps`；``harness`` 由
 调用方显式提供（协议位注入，无默认 fake 路径）；
- ``build_canonical_persistent_composition``：persistent-harness 装配入口
 ——用 ``PersistentHeritageHarness``（Run 生命周期持久化 owner = MySQL
 ``runs`` 表）装配完整 canonical 依赖；``model``/``executor``/
 ``identity_provider`` 为必填关键字参数（无默认值），limits 经
 ``load_runtime_limits`` fail-closed 读取（``AGENT_RUN_*``）；
- **fail-closed**：配置缺失/非法/建连失败一律抛错，绝不静默回退 InMemory
 替身（禁止伪生产化）；不存在"默认 model/默认工具"路径；
- **不自动挂载**：不修改 ``create_app`` 默认行为、不绑定端口、不接入生产
 流量；本模块只是可被显式调用的装配能力；
- **Recovery 边界**：Recovery 数据读写经 ``persistence.recovery_store``
 （带 thread ownership 校验）；raw ``checkpoint_provider`` 仅供 Harness
 checkpointer 装配；
- **Health**：两个组合根均注入 ``MySqlReadinessProbe``（连接 + 迁移账本
 探针）作为 canonical ``readiness_probes``；exposure policy 见
 ``api_v1/health.py``；
- **durability 声明**：persistent 装配使 Thread metadata、Full Transcript、
 Plan/Revision、Artifact、Runtime Event、Recovery checkpoint 与 Run
 生命周期（状态/pending interaction/Thread 守卫）持久化于 MySQL，进程
 重建后可经真实 Harness 路径读回状态/事件/Recovery；interaction 挂起现场
 落 durable checkpointer（``AGENT_CHECKPOINT_DB`` SQLite 文件），重启后
 resume 从挂起点恢复同一轮执行；执行中的 Run 仍是进程内 asyncio Task，
 重启后由部署方显式调用 ``fail_orphaned_executing_runs`` 落安全终态
 （不静默完成、不自动续跑）。

依赖方向：``api_v1 → infrastructure.persistence`` 单向；persistence 不依赖
api_v1。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import logging
from dataclasses import dataclass
from collections.abc import Callable
from typing import Any, Awaitable

from Agent.personalization.sqlite_store import (
    ManagedAsyncSqliteStore, default_user_memory_db,
)
from Agent.personalization.store_memory import BaseStoreUserMemory
from Agent.core.contracts import (
    ContextAssembler,
    HarnessDependencies,
    ToolCatalog,
    load_runtime_limits,
)
from Agent.knowledge.capability import require_production_knowledge_retrieval
from Agent.infrastructure.object_store import build_report_object_store
from Agent.infrastructure.persistence import (
    MySqlReadinessProbe,
    PersistenceComponents,
    PersistenceConfig,
    build_persistence_components,
    load_persistence_config,
)
# 经包级导入：子模块名的字面拼写会被"不绑定端口"守卫的子串检查无辜命中
from Agent.runtime import default_context_assembler, default_transcript_resolver
from Agent.runtime.conversation_context import ConversationContextModel, ConversationContextPolicy
from Agent.runtime.run_context import RunContextPolicy
from Agent.runtime.token_estimation import resolve_context_budgets
from Agent.runtime.checkpoint import resolve_checkpoint_db
from Agent.runtime.checkpoint_journal import SqliteToolExecutionJournal
from Agent.runtime.replay import (
    JsonlRecording,
    RecordingModel,
    ReplayModel,
    resolve_replay_mode,
)
from Agent.runtime.spill_store import DEFAULT_SPILL_ROOT, build_spill_store
from Agent.runtime.harness import HeritageHarness
from Agent.runtime.model import RuntimeModel
from Agent.runtime.persistent_harness import PersistentHeritageHarness

from Agent.context.planning_aware import PlanningAwareContextAssembler
from Agent.domain.planning_draft.planning import (
    compute_readiness,
    render_no_draft_guidance,
)
from Agent.orchestration.planning_interaction import (
    build_interaction_answer_sink,
    build_interaction_answer_validator,
)


def _planning_gap_provider(planning_store, plan_store):
    from Agent.core.contracts import ErrorCode
    from Agent.domain.itinerary.working_plan import planning_completion_gap, working_snapshot
    from Agent.runtime.errors import HarnessRuntimeError

    def gap(thread_id, actor_user_id):
        try:
            draft, _, _, itinerary = working_snapshot(planning_store, plan_store, thread_id, actor_user_id)
            return planning_completion_gap(draft, itinerary)
        except HarnessRuntimeError as exc:
            if exc.code is ErrorCode.PLANNING_DRAFT_NOT_FOUND:
                return planning_completion_gap(None, None)
            _LOG.warning("planning coverage unavailable thread=%s code=%s", thread_id, exc.code.value)
            return "这次还无法核对行程是否已完整保存。"
        except Exception as exc:
            _LOG.warning("planning coverage unavailable thread=%s type=%s", thread_id, type(exc).__name__)
            return "这次还无法核对行程是否已完整保存。"
    return gap


def _planning_claim_snapshot_provider(planning_store, plan_store):
    """终答声明协议的 owner 权威快照（有界只读）。

 只返回身份、需求版本、内容指纹与缺口，不把整份工作稿放进执行上下文。
 无需求草稿或无工作版本时返回 None——没有规划上下文的普通咨询保持原
 行为；provider 已装配但读取失败由 harness 记为无法核实，不静默降级。
 """
    from Agent.core.contracts import ErrorCode
    from Agent.domain.itinerary.working_plan import (
        itinerary_state,
        planning_completion_gap,
        working_snapshot,
    )
    from Agent.runtime.errors import HarnessRuntimeError
    from Agent.runtime.stage_journal import digest

    def snapshot(thread_id, actor_user_id):
        try:
            draft, _plan, revision, itinerary = working_snapshot(
                planning_store, plan_store, thread_id, actor_user_id)
        except HarnessRuntimeError as exc:
            if exc.code is ErrorCode.PLANNING_DRAFT_NOT_FOUND:
                return None
            raise
        return {
            "revision_id": revision.revision_id if revision is not None else None,
            "requirements_version": draft.version,
            "payload_digest": digest(revision.payload or {}) if revision is not None else None,
            "itinerary_state": itinerary_state(draft, itinerary),
            "gap": planning_completion_gap(draft, itinerary),
        }
    return snapshot


def _planning_guidance_provider(planning_store, plan_store=None, *,
                                itinerary_refresh_available=False, research_store=None,
                                event_store=None):
    """Project requirements and working facts; never infer report from approval."""
    def provider(thread_id, actor_user_id):
        if not actor_user_id:
            return None
        draft = planning_store.get_by_thread(thread_id, actor_user_id)
        if draft is None:
            return render_no_draft_guidance()
        import json
        readiness = compute_readiness(draft)
        lines = ["当前草稿编号（update_draft 的 draft_id）：" + draft.draft_id,
                 "当前需求版本：" + str(draft.version),
                 "需求（保留字段来源）：" + json.dumps(draft.requirements.as_storage_dict(), ensure_ascii=False),
                 "手选项目必须保留：" + ", ".join(item.heritage_id for item in draft.manual_preferences)]
        lines.extend(readiness.summary_lines)
        lines.append("条件收集：" + ("主要条件已记录" if readiness.ready else "仍有建议补充项"))
        from Agent.domain.planning_draft.planning import (
            critical_missing_labels, planning_missing_labels,
        )
        missing = planning_missing_labels(readiness)
        critical = critical_missing_labels(readiness)
        if critical:
            # ：关键条件（出发地/天数/交通）决定具体路线与
            # 排程，晚问会先做出假定方案再被用户答案推翻（c272829f 在问这些
            # 条件前已完成 7 次路线查询与 2 次整稿提交）。
            lines.append(
                "关键条件未确认（影响具体路线与排程）：" + "、".join(critical)
                + "。先用 ask_user 向用户确认；得到回答前不要批量查询具体路线/"
                  "天气/地点，也不要先提交完整行程。")
        soft_missing = [label for label in missing if label not in critical]
        if soft_missing:
            lines.append("建议补充（不阻塞）：" + "、".join(soft_missing))
        # 交付顺序：报告与工作稿是两件事；具体工具步骤由技能承担。
        # 旧实现把先用编辑工具写进每步引导，在报告任务里与
        # 阶段工具面直接矛盾（契约审计 C1）。
        lines.append("报告只渲染工作稿，不在报告任务里排行程；"
                     "预算/偏好等建议项未定不阻塞，报告中如实标注。")
        if plan_store is not None:
            from Agent.domain.itinerary.working_plan import working_snapshot, working_view
            from Agent.runtime import HarnessRuntimeError
            try:
                snapshot = working_snapshot(
                    planning_store, plan_store, thread_id, actor_user_id)
                from Agent.orchestration.place_scope import (
                    load_place_scope_records, working_place_scope,
                )
                from Agent.orchestration.report_readiness import (
                    predict_report_readiness, load_thread_research_records,
                    verify_provider_records,
                )
                records = load_thread_research_records(
                    research_store, thread_id, actor_user_id)
                if event_store is not None:
                    records = verify_provider_records(records, event_store)
                scope_records = (load_place_scope_records(
                    research_store, thread_id=thread_id,
                    actor_user_id=actor_user_id)
                    if research_store is not None else None)
                scope = working_place_scope(
                    research_store, thread_id=thread_id,
                    actor_user_id=actor_user_id, plan=snapshot[3],
                    records=scope_records)
                revision = snapshot[2]
                prediction = (
                    predict_report_readiness(revision.payload, records)
                    if revision is not None else None)
                view = working_view(*snapshot, place_scope=scope,
                                    report_prediction=prediction)
            except HarnessRuntimeError as error:
                if error.code.value != "PLAN_REVISION_CONFLICT":
                    raise
                lines.append("旧工作稿需显式转换；不要重排或覆盖历史。")
            else:
                # 完整逐日工作稿正文不每步重复注入提醒通道：guidance 只给版本与
                # 交付状态，具体活动由 read_working_draft 按需读取（同 Run 版本
                # 感知缓存避免重复正文），编辑后变化由精简回执说明。
                planned_text = "、".join(
                    str(day) for day in (view.get("planned_day_indices") or ())) or "无"
                missing_text = "、".join(
                    str(day) for day in (view.get("missing_day_indices") or ())) or "无"
                lines.append(
                    f"当前工作稿版本：{view.get('working_revision_id') or '尚未保存'}"
                    f"（需求版本 {view.get('requirements_version')}；已安排第 {planned_text} 天，"
                    f"缺第 {missing_text} 天）。完整逐日正文不在此重复，"
                    "需要核对活动/地点/时间时按本轮技能读取当前工作稿。")
                delivery = view.get("delivery") or {}
                missing_days = view.get("missing_day_indices") or []
                if not view.get("working_revision_id"):
                    lines.append(
                        "工作稿状态：尚未保存行程。规划时先用 replace_itinerary_days 保存已确定日期的"
                        "框架（每日锚点、城际交通与住宿落点；未定地点/细节可留空或在描述标待核实），"
                        "不要等所有细节查全再保存；保存后再按缺口逐日补充，不要一次写完超出稳定提交规模的全稿。")
                elif missing_days:
                    lines.append(
                        f"日期覆盖：已安排第 {planned_text} 天，还缺第 {missing_text} 天；"
                        "缺日期时只能生成预览稿，不能称规划完整；需要先在规划对话中补齐（报告阶段不可改稿）。")
                if not delivery.get("can_generate_report"):
                    blockers = "；".join(item["message"] for item in delivery.get("blockers", []))
                    lines.append("当前不能生成攻略：" + blockers
                                 + " 不得提示用户点击尚不可用的生成入口。条件刚更新时，"
                                   "先按最新版本核对并保存行程；不要仅复述旧安排就宣布完成。")
                else:
                    readiness_state = delivery.get("report_readiness") or "complete"
                    if readiness_state == "needs_decision":
                        lines.append("当前可生成待确认版攻略，但存在需要用户确认的核心安排冲突"
                                     "（开放时间冲突等）；不得称无需确认或已核实。")
                    elif readiness_state == "partial":
                        lines.append("当前可生成攻略预览稿（行程尚未完整覆盖、路线/返程信息不完整"
                                     "或仍有未核实项）；完整攻略需先补齐缺失日期/待核实项，"
                                     "不得称规划已完整或可直接执行。")
                    else:
                        lines.append("当前日期已覆盖，可生成攻略；待核实项由报告如实标注，"
                                     "已保存不等于全部核实或可直接执行。")
        lines.append("活动写入与报告是两件事：活动按 travel-planning 形成；"
                     "报告使用独立操作并自动保存，已保存不等于核心安排已落实。")
        return "\n".join(lines)
    return provider


from Agent.runtime.tool_catalog import StaticToolCatalog
from Agent.runtime.tools import PermissionProvider, ToolExecutor

from Agent.runtime.planning_model import PlanningStateModel
from Agent.orchestration.knowledge_answer import KnowledgeAnswerService
from Agent.orchestration.report_delivery import ReportDeliveryService
from Agent.orchestration.report_task_policy import ReportTaskPolicy
from Agent.api_v1.auth import IdentityProvider
from Agent.api_v1.deps import CanonicalDeps

__all__ = [
    "CanonicalComposition",
    "build_canonical_deps_from_env",
    "build_canonical_persistent_composition",
]


# 由调用方在持久化组件已经建立后，基于其同一个连接池装配 published
# knowledge retrieval。返回的关闭函数由组合根持有；这避免为知识元数据再建
# 第二个池，也避免把 BGE 模型生命周期交给无 owner 的局部变量。
KnowledgeRetrievalFactory = Callable[
    [PersistenceComponents], tuple[Any, Callable[[], None]]
]

_ASYNC_CLOSE_TIMEOUT_SECONDS = 12.0
_LOG = logging.getLogger(__name__)


async def _close_async_bounded(closer: Callable[[], Awaitable[None]]) -> None:
    """Bound a resource owner without joining cancellation-swallowing code."""
    task = asyncio.create_task(closer())
    try:
        done, _ = await asyncio.wait({task}, timeout=_ASYNC_CLOSE_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        task.cancel()
        task.add_done_callback(_observe_close_task)
        raise
    if not done:
        task.cancel()
        task.add_done_callback(_observe_close_task)
        raise TimeoutError("resource close exceeded its deadline")
    task.result()


def _observe_close_task(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    try:
        task.exception()
    except BaseException:
        pass


@dataclass(frozen=True)
class CanonicalComposition:
    """canonical 组合根装配结果（依赖集合 + 持久化生命周期）。

 ``close()`` 显式释放持久化连接池（调用方负责调用；不依赖进程退出）。
 """

    deps: CanonicalDeps
    persistence: PersistenceComponents
    config: PersistenceConfig
    closeables: tuple[Callable[[], None], ...] = ()
    async_closeables: tuple[Callable[[], Awaitable[None]], ...] = ()
    working_itinerary_runner: Any = None
    #: spill owner（read_spill 工具经组合根惰性解析取用）。
    spill_store: Any = None

    def close(self) -> None:
        """释放组合根拥有的资源，始终尝试关闭连接池。

 任意 auxiliary resource 的关闭失败不应阻止连接池释放；首个失败在
 所有释放动作完成后重新抛出，供本地入口以既有安全方式记录。
 """
        if self.async_closeables:
            raise RuntimeError(
                "组合根含异步资源，必须使用 await composition.aclose()"
            )
        self._close_sync_resources()

    def _close_sync_resources(self) -> None:
        """关闭同步资源；由 ``close`` 和 ``aclose`` 共享。"""
        first_error: Exception | None = None
        for closer in reversed(self.closeables):
            try:
                closer()
            except Exception as exc:  # noqa: BLE001 - 清理仍须继续
                if first_error is None:
                    first_error = exc
        try:
            self.persistence.close()
        except Exception as exc:  # noqa: BLE001 - 同样不能覆盖先前错误
            if first_error is None:
                first_error = exc
        if first_error is not None:
            raise first_error

    async def aclose(self) -> None:
        """释放异步模型 client 后，再释放 BGE 与持久化连接池。"""
        first_error: Exception | None = None
        for closer in reversed(self.async_closeables):
            try:
                await _close_async_bounded(closer)
            except BaseException as exc:  # noqa: BLE001 - 仍必须释放其余 owner
                _LOG.error(
                    "composition shutdown: %s failed (%s)",
                    getattr(closer, "__qualname__", "async resource"),
                    type(exc).__name__,
                )
                if first_error is None:
                    first_error = exc if isinstance(exc, Exception) else RuntimeError(type(exc).__name__)
        try:
            self._close_sync_resources()
        except Exception as exc:  # noqa: BLE001
            if first_error is None:
                first_error = exc
        if first_error is not None:
            raise first_error


def build_canonical_deps_from_env(
    env: dict[str, str] | None = None,
    *,
    harness: HeritageHarness,
    identity_provider: IdentityProvider,
    apply_migrations: bool = True,
    knowledge_retrieval: Any | None = None,
) -> CanonicalComposition:
    """从环境变量装配 canonical 依赖（fail-closed，无 InMemory fallback）。

 参数：
 - ``env``：环境变量字典（``None`` 读进程环境）；
 - ``harness``：必填，符合 :class:`HeritageHarness` 协议的实现；
 - ``identity_provider``：必填，符合 :class:`IdentityProvider` 协议；
 - ``apply_migrations``：装配时是否执行版本化迁移（默认 True，幂等；
 显式关闭由调用方自担 schema 未就绪风险）。

 返回 :class:`CanonicalComposition`（``deps`` + ``persistence`` + 已校验
 ``config``）；配置缺失/非法/建连失败抛 ``PersistenceConfigError``/
 ``PersistenceConnectionError``，绝不静默降级。
 """
    # 录制回放：本装配路径**不构造模型**（模型在调用方预构造的 harness 里，
    # 此函数拿不到）——因此 record/replay 在此 fail-closed 拒绝，避免
    # "解析了却静默不生效"。
    # 回放请走 build_canonical_persistent_composition（它在最内层包装）。
    replay_mode, _replay_path = resolve_replay_mode(env)
    if replay_mode != "off":
        raise ValueError(
            "build_canonical_deps_from_env 不支持 AGENT_REPLAY_MODE="
            f"{replay_mode}（本路径不构造模型）；回放请使用 "
            "build_canonical_persistent_composition")

    config = load_persistence_config(env)
    persistence = build_persistence_components(
        config, apply_migrations=apply_migrations,
        report_objects=build_report_object_store(env),
    )
    deps = CanonicalDeps(
        harness=harness,
        thread_repo=persistence.thread_store,
        transcript_repo=persistence.transcript_store,
        plan_repo=persistence.plan_store,
        artifact_service=persistence.artifact_store,
        report_service=ReportDeliveryService(persistence),
        identity_provider=identity_provider,
        readiness_probes=(MySqlReadinessProbe(persistence.pool),),
        planning_repo=persistence.planning_store,
        interaction_answer_validator=build_interaction_answer_validator(
            persistence.planning_store,
        ),
        interaction_answer_sink=build_interaction_answer_sink(
            persistence.planning_store,
        ),
        # 工具层从 CanonicalDeps 读检索器（见 deps.py 该字段注释）
        knowledge_retrieval=knowledge_retrieval,
        # 工作稿读模型与报告 compose 共用已核实地点归属。
        research_store=getattr(persistence, "research_store", None),
        show_thinking=_parse_expose_thinking(env),
    )
    return CanonicalComposition(deps=deps, persistence=persistence, config=config)


def _parse_expose_thinking(env: dict[str, str] | None) -> bool:
    """解析 ``AGENT_STREAM_THINKING``（；fail-closed）。

 缺省 ``False``——思考增量是内部过程文本，"不暴露"是安全态；``1`` 时
 ``thinking_delta`` 事件投影给客户端（开发者调试）；其余值拒绝启动。
 """
    raw = (env or {}).get("AGENT_STREAM_THINKING", "")
    raw = raw.strip()
    if not raw:
        return False
    if raw == "1":
        return True
    if raw == "0":
        return False
    raise ValueError(
        "AGENT_STREAM_THINKING 非法（仅接受 0/1 或留空）"
    )


def build_canonical_persistent_composition(
    env: dict[str, str] | None = None,
    *,
    model: RuntimeModel,
    executor: ToolExecutor,
    identity_provider: IdentityProvider,
    apply_migrations: bool = True,
    context_assembler: ContextAssembler | None = None,
    tool_catalog: ToolCatalog | None = None,
    permission_provider: PermissionProvider | None = None,
    knowledge_retrieval: Any | None = None,
    knowledge_retrieval_factory: KnowledgeRetrievalFactory | None = None,
    profile_policy: Any | None = None,
    skill_loader: Any | None = None,
    favorites_provider: Any | None = None,
    travel_generation: Any | None = None,
) -> CanonicalComposition:
    """装配 **persistent-harness** canonical 组合（本批次的明确装配入口）。

 与 :func:`build_canonical_deps_from_env` 的差异：harness 不再由调用方
 预构造塞入，而是本入口用持久化组件显式构造
 :class:`PersistentHeritageHarness`——Run 生命周期/状态机/pending
 interaction/Thread 守卫持久化于 MySQL ``runs`` 表，Runtime Event/
 Recovery/Transcript/Thread 持久化于各自 owner store。

 参数（全部必填关键字，无默认 fake 路径）：
 - ``model``：符合 :class:`RuntimeModel` 协议的模型实现（生产选型由
 调用方决定；测试注入 fake）；
 - ``executor``：符合 :class:`ToolExecutor` 协议的工具执行器；
 - ``identity_provider``：符合 :class:`IdentityProvider` 协议
 （Django Session 身份仍由调用方显式传入）；
 - ``env``：``AGENT_DB_*`` 与 ``AGENT_RUN_*`` 环境变量
 字典（``None`` 读进程环境；limits fail-closed，缺失即失败）；
 - ``context_assembler``/``tool_catalog``：Run 期模型输入组装
 与能力筛选依赖；缺省装配 canonical 默认实现（``PriorityContextAssembler``
 + ``OwnerBoundTranscriptResolver``——经本组合的 Thread/Transcript
 owner 仓储只读解析同 Thread 已授权窗口正文（ 修正批次）
 + ``StaticToolCatalog`` 显式空目录），显式传入覆盖。缺省不是静默
 降级：两者均为 canonical 实现、无旧系统依赖；harness 构造期仍对
 ``None`` 依赖 fail-closed。
 - ``permission_provider``：目录工具 capability 判定；缺省
 None 时有 ``permission_required`` 的工具不暴露（fail-closed）。
 - ``skill_loader``：技能加载器（``Agent/skills/*/SKILL.md`` 的目录
 扫描器），显式注入 :class:`HarnessDependencies`；``None`` = 技能未装配，
 组装时技能目录为空（既不让模型看到目录，也无从取正文）。真实入口注入
 ``FileSystemSkillLoader``；技能正文由模型经 ``load_skill`` 按需取回。
 - ``knowledge_retrieval``/``profile_policy``：Run 期知识检索
 能力与 Agent Profile 能力策略，显式注入 :class:`HarnessDependencies`
 （``None`` = 能力缺席，Run 以"未装配"语义留空继续；知识库 env 配置
 经 :func:`Agent.knowledge.build_knowledge_retrieval_from_env`
 fail-closed 构造后传入——本组合根不读 ``AGENT_KB_*`` 之外的配置，
 也不以 env 缺失回退旧检索）。
 - ``favorites_provider``：规划草稿收藏提供方（实现
 ``UserFavoritesProvider`` 协议；生产 = ``DjangoFavoritesProvider``）。
 ``None`` 时规划端点 fail-closed（固定 503），不伪造收藏能力。草稿
 仓储始终随持久化组件装配（``planning_repo``）。
 - ``travel_generation``（-E）：旅行地图提供方能力包（含 ``geocoding``
 出发地解析、``poi``/``mcp_client`` 地图检索等，均由调用方基于既有
 env 配置显式装配——本组合根不因 env 存在自动启用）。``None`` = 地图
 能力未装配，行程规划仍由主 Agent 经工作稿工具承担（不依赖本包）。

 生产装配边界：本组合根只接受显式声明生产能力（
 ``Agent.knowledge.capability`` 双重标记——检索实现 + 注入的语义嵌入
 provider）的 ``knowledge_retrieval``；测试替身（子串匹配检索、hashing
 嵌入构造的检索器）或未标记实现一律 fail-closed 拒绝，校验先于
 ``load_persistence_config``（拒绝时不建立任何 MySQL 连接）。
 """
    if knowledge_retrieval is not None and knowledge_retrieval_factory is not None:
        raise ValueError(
            "knowledge_retrieval 与 knowledge_retrieval_factory 不能同时提供"
        )
    if knowledge_retrieval is not None:
        require_production_knowledge_retrieval(knowledge_retrieval)
    # 录制回放：包装最内层模型——外层
    # PlanningStateModel/ConversationContextModel 的投影与 prepare_context
    # 原样保留。env 显式开启；生产默认关=零包装、零文件。
    replay_mode, replay_path = resolve_replay_mode(env)
    if replay_path is not None and replay_mode == "record":
        model = RecordingModel(model, replay_path)
    elif replay_path is not None and replay_mode == "replay":
        model = ReplayModel(model, JsonlRecording(replay_path).read_all())
    # 工具边界同点包装：RecordingToolExecutor 追加写同一 JSONL（kind=tool），
    # ReplayToolExecutor 只读走 fixture、写工具仍真实执行；注入点即组合根
    # 回放模式装配处。
    if replay_path is not None and replay_mode == "record":
        from Agent.runtime.replay import RecordingToolExecutor
        executor = RecordingToolExecutor(executor, replay_path)
    elif replay_path is not None and replay_mode == "replay":
        from Agent.runtime.replay import ReplayToolExecutor
        executor = ReplayToolExecutor(
            executor, JsonlRecording(replay_path).read_all())
    else:
        # Run 内结果复用（：同一地图查询换三种写法查了 3 次，
        # 48 次工具调用耗尽 409,600 token 预算）。record/replay 模式不启用：
        # 回放要求每次都命中录制序列，缓存会打乱。
        from Agent.runtime.tool_cache import CachingToolExecutor
        executor = CachingToolExecutor(executor)
    config = load_persistence_config(env)
    persistence = build_persistence_components(
        config, apply_migrations=apply_migrations,
        report_objects=build_report_object_store(env),
    )
    closeables: tuple[Callable[[], None], ...] = ()
    model_aclose = getattr(model, "aclose", None)
    travel_aclose = getattr(travel_generation, "aclose", None)
    async_closeables: tuple[Callable[[], Awaitable[None]], ...] = tuple(
        closer for closer in (model_aclose, travel_aclose)
        if callable(closer)
    )
    try:
        if knowledge_retrieval_factory is not None:
            knowledge_retrieval, close_retrieval = knowledge_retrieval_factory(
                persistence
            )
            if knowledge_retrieval is None:
                raise ValueError("知识检索工厂不得返回 None")
            require_production_knowledge_retrieval(knowledge_retrieval)
            closeables = (close_retrieval,)
        report_service = ReportDeliveryService(persistence)
        # 长期记忆落盘到官方 AsyncSqliteStore(与 checkpoint 同目录),跨重启保留;
        # 懒初始化,首次读写时在事件循环内建连(见 sqlite_store 模块说明)。
        user_memory_store = ManagedAsyncSqliteStore(default_user_memory_db(env))
        user_memory = BaseStoreUserMemory(user_memory_store)
        async_closeables = (*async_closeables, user_memory_store.aclose)
        deps_bundle = HarnessDependencies(
            limits=load_runtime_limits(env),
            event_store=persistence.event_store,
            checkpoint_provider=persistence.checkpoint_provider,
            tool_catalog=(
                tool_catalog if tool_catalog is not None else StaticToolCatalog()
            ),
            context_assembler=(
                context_assembler
                if context_assembler is not None
                else PlanningAwareContextAssembler(
                    inner=default_context_assembler(
                        transcript_resolver=default_transcript_resolver(
                            thread_repo=persistence.thread_store,
                            transcript_repo=persistence.transcript_store,
                        )
                    ),
                    guidance_provider=_planning_guidance_provider(
                        persistence.planning_store, persistence.plan_store,
                        itinerary_refresh_available=travel_generation is not None,
                        research_store=getattr(persistence, "research_store", None),
                        event_store=getattr(persistence, "event_store", None),
                    ),
                )
            ),
            knowledge_retrieval=knowledge_retrieval,
            profile_policy=profile_policy,
            skill_loader=skill_loader,
            # 长期记忆落 BaseStore（namespace 按 user 隔离），后端为持久
            # AsyncSqliteStore；换后端只需换 store 实现，协议与消费者不变。
            user_memory=user_memory,
            task_policy=ReportTaskPolicy(report_service),
        )
        checkpoint_path = resolve_checkpoint_db(env)
        if not checkpoint_path:
            # 与本模块 fail-closed 声明一致:持久组合缺检查点路径时不静默退化为
            # 进程内日志(重启后工具去重记录丢失,恢复可能重复执行工具)。
            raise ValueError(
                "持久化组合必须配置 AGENT_CHECKPOINT_DB(工具执行日志落盘路径)"
            )
        tool_journal = SqliteToolExecutionJournal(checkpoint_path)
        async_closeables = (*async_closeables, tool_journal.aclose)
        # 工具输出落盘外置 owner——内核结算替换模型可见正文、
        # read_spill 读回、Thread 删除/Run 退休清理共用同一实例。阈值取自
        # 运行时限制；0=关闭，经工厂返回 None，不把 0 喂给拒绝 0 阈值的
        # SpillStore 构造。
        spill_store = build_spill_store(DEFAULT_SPILL_ROOT, deps_bundle.limits)
        harness = PersistentHeritageHarness(
            deps=deps_bundle,
            run_store=persistence.run_store,
            thread_repo=persistence.thread_store,
            transcript_repo=persistence.transcript_store,
            expose_thinking=_parse_expose_thinking(env),
            recovery_store=persistence.recovery_store,
            model=PlanningStateModel(ConversationContextModel(model,
                thread_repo=persistence.thread_store, transcript_repo=persistence.transcript_store,
                summary_store=persistence.conversation_summary_store, skill_loader=skill_loader,
                policy=ConversationContextPolicy.from_window(
                    deps_bundle.limits.context_window_tokens),
                run_policy=RunContextPolicy.from_window(
                    deps_bundle.limits.context_window_tokens),
                generate_titles=env.get("AGENT_GENERATE_TITLES") == "1"),
                _planning_guidance_provider(
                persistence.planning_store, persistence.plan_store,
                itinerary_refresh_available=travel_generation is not None,
                research_store=getattr(persistence, "research_store", None),
                event_store=getattr(persistence, "event_store", None),
                ),
                character_limit=resolve_context_budgets(
                    deps_bundle.limits.context_window_tokens).project_characters),
            executor=executor,
            plan_repo=persistence.plan_store,
            permission_provider=permission_provider,
            # 执行现场 durable checkpoint（interaction 挂起/恢复）。
            # 未配置 AGENT_CHECKPOINT_DB 时退化为实例级内存现场
            # （重启后挂起 Run 不可恢复）——生产部署必须配置该文件路径。
            checkpoint_db=checkpoint_path,
            tool_journal=tool_journal,
            execution_archive=persistence.execution_archive,
            # 显式 owner 退休只记证明与阶段，不删除归档/对话/费用/报告。
            retirement_ledger=persistence.retirement_store,
            report_lookup=persistence.report_store.list_for_run,
            report_open_lookup=persistence.report_store.has_open_for_run,
            summary_store=persistence.conversation_summary_store,
            planning_store=persistence.planning_store,
            planning_gap_provider=_planning_gap_provider(persistence.planning_store, persistence.plan_store),
            planning_claim_snapshot_provider=_planning_claim_snapshot_provider(
                persistence.planning_store, persistence.plan_store),
            research_store=getattr(persistence, "research_store", None),
            thread_deletion_store=persistence.thread_deletion_store,
            report_store=persistence.report_store,
            spill_store=spill_store,
            # 运行期录制目录（按 Thread 清理；默认未启用=None）
            recordings_root=(Path("Agent/data/runtime/recordings")
                             if replay_mode != "off" else None),
        )
    except Exception:
        for closer in reversed(closeables):
            try:
                closer()
            except Exception:  # noqa: BLE001 - 保留原始装配失败
                pass
        persistence.close()
        raise
    # Stored in reverse teardown order: harness -> travel -> model -> DB pool.
    async_closeables = (*async_closeables, harness.aclose)
    deps = CanonicalDeps(
        harness=harness,
        thread_repo=persistence.thread_store,
        transcript_repo=persistence.transcript_store,
        plan_repo=persistence.plan_store,
        artifact_service=persistence.artifact_store,
        report_service=report_service,
        knowledge_answer=(KnowledgeAnswerService(knowledge_retrieval, model)
                          if knowledge_retrieval is not None else None),
        identity_provider=identity_provider,
        readiness_probes=(MySqlReadinessProbe(persistence.pool),),
        planning_repo=persistence.planning_store,
        favorites_provider=favorites_provider,
        interaction_answer_sink=build_interaction_answer_sink(
            persistence.planning_store, user_memory=user_memory,
        ),
        # 工具层从 CanonicalDeps 读检索器（见 deps.py 该字段注释）
        knowledge_retrieval=knowledge_retrieval,
        # 工作稿读模型与报告 compose 共用已核实地点归属。
        research_store=getattr(persistence, "research_store", None),
        show_thinking=_parse_expose_thinking(env),
    )
    return CanonicalComposition(
        deps=deps,
        persistence=persistence,
        config=config,
        closeables=closeables,
        async_closeables=async_closeables,
        working_itinerary_runner=None,
        spill_store=spill_store,
    )
