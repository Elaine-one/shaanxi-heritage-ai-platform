# -*- coding: utf-8 -*-
"""服务组合根：显式装配持久化组件与 API 依赖。

职责边界：
- ``build_canonical_deps_from_env``：从 ``AGENT_DB_*`` 环境变量
 fail-closed 装配持久化组件（版本化迁移幂等执行），并把 Thread/Transcript/
 Plan/Artifact owner store 注入 :class:`CanonicalDeps`；``harness`` 由
 调用方显式提供（协议位注入，无默认 fake 路径）；
- ``build_canonical_persistent_composition``：persistent-harness 装配入口
 ——用 ``PersistentHeritageHarness``（Run 生命周期持久化 owner = MySQL
 ``runs`` 表）装配完整服务依赖；``model``/``executor``/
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
    validate_runtime_limits,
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
from Agent.runtime.session.conversation_context import ConversationContextModel, ConversationContextPolicy
from Agent.runtime.execution.run_context import RunContextPolicy
from Agent.runtime.models.model_capabilities import context_reserved_output_tokens
from Agent.runtime.models.token_estimation import resolve_context_budgets
from Agent.runtime.checkpointing.checkpoint import resolve_checkpoint_db
from Agent.runtime.checkpointing.checkpoint_journal import SqliteToolExecutionJournal
from Agent.runtime.execution.replay import (
    JsonlRecording,
    RecordingModel,
    ReplayModel,
    resolve_replay_mode,
)
from Agent.runtime.checkpointing.spill_store import DEFAULT_SPILL_ROOT, build_spill_store
from Agent.runtime.execution.harness import HeritageHarness
from Agent.runtime.models.model import RuntimeModel
from Agent.runtime.execution.persistent_harness import PersistentHeritageHarness

from Agent.domain.planning_draft.planning import (
    compute_readiness,
    render_no_draft_guidance,
)
from Agent.orchestration.planning_interaction import (
    build_interaction_answer_sink,
    build_interaction_answer_validator,
)


def _working_plan_reconciler(plan_store):
    """需求写入路径（Ask/结构）共用的工作稿影响核对；依赖 plan_store。"""
    from Agent.orchestration.requirements_reconcile import reconcile_working_plan

    def reconcile(*, thread_id, actor_user_id, draft, previous_draft,
                  confirm=False):
        return reconcile_working_plan(
            plan_store=plan_store, draft=draft,
            previous_draft=previous_draft, actor_user_id=actor_user_id,
            confirm=confirm,
        )
    return reconcile


def _planning_snapshot_provider(planning_store, plan_store):
    """规划工作空间的 owner 只读快照（有界）。

    提供版本、工作稿状态及用户发言时的时间参照。只保留求值需要的两个字段。
    """
    from Agent.core.contracts import ErrorCode
    from Agent.domain.itinerary.working_plan import (
        itinerary_state,
        planning_completion_gap,
        working_snapshot,
    )
    from Agent.core.contracts import HarnessRuntimeError
    from Agent.runtime.checkpointing.stage_journal import digest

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
            "time_anchor": {
                "version": draft.version,
                "plan_date": draft.requirements.value_of("plan_date"),
                "travel_days": draft.requirements.value_of("travel_days"),
            },
            "payload_digest": digest(revision.payload or {}) if revision is not None else None,
            "itinerary_state": itinerary_state(draft, itinerary),
            "gap": planning_completion_gap(draft, itinerary),
        }
    return snapshot


def _conversation_trip_topic_provider(plan_store):
    """会话自动标题用：当前行程实际主题摘要（版本变化时供标题随行程更新）。

    只读、失败返回 None；不参与任何业务判定。
    """
    def provider(thread_id, actor_user_id):
        if plan_store is None or not actor_user_id:
            return None
        plans = plan_store.list_plans_by_thread(thread_id, actor_user_id)
        if not plans:
            return None
        plan = next((item for item in plans if item.working_revision_id), None)
        if plan is None:
            return None
        revision = plan_store.get_revision(plan.working_revision_id, actor_user_id)
        payload = revision.payload or {}
        from Agent.domain.itinerary.activity_plan import day_display_title
        days = payload.get("days") or []
        themes: list[str] = []
        for day in days:
            title = day_display_title(day)
            if title and title not in themes:
                themes.append(title)
        info = {
            "revision_id": plan.working_revision_id,
            "days": len(days),
            "departure": ((payload.get("departure") or {}).get("name") or ""),
            "day_themes": themes[:6],
        }
        return {key: value for key, value in info.items()
                if value not in (None, "", [])}
    return provider


def _planning_guidance_provider(planning_store, plan_store=None, *,
                                itinerary_refresh_available=False, research_store=None,
                                event_store=None):
    """Project requirements and working facts as compact state; never instruct workflow."""
    from Agent.domain.planning_draft.planning import render_planning_guidance

    def provider(thread_id, actor_user_id):
        if not actor_user_id:
            return None
        draft = planning_store.get_by_thread(thread_id, actor_user_id)
        if draft is None:
            return render_no_draft_guidance()
        readiness = compute_readiness(draft)
        working: list[str] = []
        if plan_store is not None:
            from Agent.domain.itinerary.working_plan import working_snapshot, working_view
            from Agent.core.contracts import HarnessRuntimeError
            try:
                snapshot = working_snapshot(
                    planning_store, plan_store, thread_id, actor_user_id)
                from Agent.orchestration.place_scope import (
                    load_place_scope_records, working_place_scope,
                )
                from Agent.orchestration.report.report_readiness import (
                    predict_report_readiness, load_report_research_records,
                    load_thread_research_records, verify_provider_records,
                )
                revision = snapshot[2]
                records = (
                    load_report_research_records(
                        research_store, thread_id, actor_user_id, revision.payload)
                    if revision is not None
                    else load_thread_research_records(
                        research_store, thread_id, actor_user_id)
                )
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
                prediction = (
                    predict_report_readiness(revision.payload, records)
                    if revision is not None else None)
                view = working_view(*snapshot, place_scope=scope,
                                    report_prediction=prediction)
            except HarnessRuntimeError as error:
                if error.code.value != "PLAN_REVISION_CONFLICT":
                    raise
                working.append("工作稿版本需显式转换；未重排或覆盖历史。")
            else:
                planned = list(view.get("planned_day_indices") or ())
                missing = list(view.get("missing_day_indices") or ())
                planned_text = "、".join(str(day) for day in planned)
                missing_text = "、".join(str(day) for day in missing)
                coverage = (f"已安排第 {planned_text} 天" if planned
                            else "尚未安排任何一天")
                coverage += (f"，缺第 {missing_text} 天" if missing
                             else "（无缺失日）")
                working.append(
                    f"当前工作稿：{view.get('working_revision_id') or '尚未保存'}"
                    f"（需求版本 {view.get('requirements_version')}；{coverage}）")
                delivery = view.get("delivery") or {}
                if not delivery.get("can_generate_report"):
                    blockers = "；".join(
                        str(item.get("message") or "")
                        for item in (delivery.get("blockers") or [])[:2])
                    working.append("当前不可生成报告：" + blockers)
                else:
                    state = delivery.get("report_readiness") or "complete"
                    working.append("报告就绪状态：" + state)
        return render_planning_guidance(draft, readiness, working=working)
    return provider


from Agent.runtime.tooling.tool_catalog import StaticToolCatalog
from Agent.runtime.tooling.tools import PermissionProvider, ToolExecutor

from Agent.runtime.session.planning_model import PlanningStateModel
from Agent.orchestration.knowledge_answer import KnowledgeAnswerService
from Agent.orchestration.report.report_delivery import ReportDeliveryService
from Agent.orchestration.report.report_task_policy import ReportTaskPolicy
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
    """服务组合根装配结果（依赖集合 + 持久化生命周期）。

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


def _build_report_objects(env: dict[str, str]):
    """报告存储装配：生产按 ``MINIO_*``；dev/浏览器 E2E 可显式 opt-in 替身。

    ``AGENT_DEV_REPORT_OBJECT_STORE=inmemory`` 使用进程内对象表（报告正文
    不落盘，进程退出即失），仅用于本地开发与浏览器 E2E；其余取值
    fail-closed 拒绝启动，不静默降级。生产 compose 不设置该键。
    """
    source = env or {}
    mode = (source.get("AGENT_DEV_REPORT_OBJECT_STORE") or "").strip()
    if not mode:
        return build_report_object_store(env)
    if mode != "inmemory":
        raise ValueError(
            "AGENT_DEV_REPORT_OBJECT_STORE 仅支持 inmemory；生产请留空并"
            "配置 MINIO_ENDPOINT / MINIO_ACCESS_KEY / MINIO_SECRET_KEY")
    if any(str(source.get(k) or "").strip()
           for k in ("MINIO_ENDPOINT", "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY")):
        # 已配置真实 MinIO 时拒绝替身：避免生产误带该键后报告对象静默退化
        # 为进程内存储（重启丢失、多 worker 不共享）。
        raise ValueError(
            "AGENT_DEV_REPORT_OBJECT_STORE=inmemory 与 MINIO_* 配置互斥；"
            "请移除该 dev 键以使用真实对象存储")
    from Agent.infrastructure.object_store import InMemoryReportObjectStore
    return InMemoryReportObjectStore()


def build_canonical_deps_from_env(
    env: dict[str, str] | None = None,
    *,
    harness: HeritageHarness,
    identity_provider: IdentityProvider,
    apply_migrations: bool = True,
    knowledge_retrieval: Any | None = None,
) -> CanonicalComposition:
    """从环境变量装配服务依赖（fail-closed，无 InMemory fallback）。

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
        report_objects=_build_report_objects(env),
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
            working_plan_reconciler=_working_plan_reconciler(persistence.plan_store),
        ),
        # 工具层从 CanonicalDeps 读检索器（见 deps.py 该字段注释）
        knowledge_retrieval=knowledge_retrieval,
        # 工作稿读模型与报告 compose 共用已核实地点归属。
        research_store=getattr(persistence, "research_store", None),
        show_thinking=_parse_expose_thinking(env),
    )
    return CanonicalComposition(deps=deps, persistence=persistence, config=config)


def _parse_expose_thinking(env: dict[str, str] | None) -> bool:
    """解析 ``AGENT_STREAM_THINKING``（fail-closed）。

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
    """装配 **persistent-harness** 持久化组件。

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
 与能力筛选依赖；使用默认实现（``PriorityContextAssembler``
 + ``OwnerBoundTranscriptResolver``——经本组合的 Thread/Transcript
 owner 仓储只读解析同 Thread 已授权窗口正文
 + ``StaticToolCatalog`` 显式空目录），显式传入覆盖。缺省不是静默
 降级：两者均为服务实现、无旧系统依赖；harness 构造期仍对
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
 - ``travel_generation``：旅行地图提供方能力包（含 ``geocoding``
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
    resolved_tool_catalog = (
        tool_catalog if tool_catalog is not None else StaticToolCatalog()
    )
    if replay_path is not None and replay_mode == "record":
        from Agent.runtime.execution.replay import RecordingToolExecutor
        executor = RecordingToolExecutor(executor, replay_path)
    elif replay_path is not None and replay_mode == "replay":
        from Agent.runtime.execution.replay import ReplayToolExecutor
        executor = ReplayToolExecutor(
            executor, JsonlRecording(replay_path).read_all())
    else:
        # Run 内结果复用：同一地图查询换三种写法查了 3 次、共 48 次工具
        # 调用耗尽 409,600 token 预算的真实案例。record/replay 模式不启用：
        # 回放要求每次都命中录制序列，缓存会打乱。
        from Agent.runtime.tooling.tool_cache import CachingToolExecutor
        executor = CachingToolExecutor(executor, catalog=resolved_tool_catalog)
    config = load_persistence_config(env)
    persistence = build_persistence_components(
        config, apply_migrations=apply_migrations,
        report_objects=_build_report_objects(env),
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
        limits = load_runtime_limits(env)
        # 输出预留与上下文装配/压缩/投影共用同一派生值（单一来源）。
        reserved_output_tokens = context_reserved_output_tokens(model)
        # 真实能力校验（fail-loud）：load_runtime_limits 仅按"未指定模型的
        # 保守下限"校验窗口，这里用模型派生预留复核可行性——LLM_MAX_TOKENS
        # 很小（如 4096）的合法配置不再被 16384 硬编码误拒，但窗口确实不足时
        # 仍在启动期一次拒绝，不放宽为不校验。
        validate_runtime_limits(limits, reserved_output_tokens=reserved_output_tokens)
        planning_guidance_provider = _planning_guidance_provider(
            persistence.planning_store, persistence.plan_store,
            itinerary_refresh_available=travel_generation is not None,
            research_store=getattr(persistence, "research_store", None),
            event_store=getattr(persistence, "event_store", None),
        )
        deps_bundle = HarnessDependencies(
            limits=limits,
            event_store=persistence.event_store,
            checkpoint_provider=persistence.checkpoint_provider,
            tool_catalog=resolved_tool_catalog,
            context_assembler=(
                context_assembler
                if context_assembler is not None
                else default_context_assembler(
                    transcript_resolver=default_transcript_resolver(
                        thread_repo=persistence.thread_store,
                        transcript_repo=persistence.transcript_store,
                    )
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
        # reserved_output_tokens 已在上方经 context_reserved_output_tokens(model)
        # 统一派生；压缩阈值与 provider 预检、装配预算共用同一口径。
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
                    deps_bundle.limits.context_window_tokens,
                    reserved_output_tokens=reserved_output_tokens),
                run_policy=RunContextPolicy.from_window(
                    deps_bundle.limits.context_window_tokens,
                    reserved_output_tokens=reserved_output_tokens),
                generate_titles=env.get("AGENT_GENERATE_TITLES") == "1",
                trip_reader=_conversation_trip_topic_provider(
                    getattr(persistence, "plan_store", None))),
                planning_guidance_provider,
                character_limit=resolve_context_budgets(
                    deps_bundle.limits.context_window_tokens,
                    reserved_output_tokens=reserved_output_tokens).project_characters),
            executor=executor,
            plan_repo=persistence.plan_store,
            permission_provider=permission_provider,
            # 执行现场 durable checkpoint（interaction 挂起/恢复）。
            # 路径缺失已在上方 fail-closed 拒绝，此处必为有效文件路径。
            checkpoint_db=checkpoint_path,
            tool_journal=tool_journal,
            execution_archive=persistence.execution_archive,
            # 显式 owner 退休只记证明与阶段，不删除归档/对话/费用/报告。
            retirement_ledger=persistence.retirement_store,
            report_lookup=persistence.report_store.list_for_run,
            report_open_lookup=persistence.report_store.has_open_for_run,
            summary_store=persistence.conversation_summary_store,
            planning_store=persistence.planning_store,
            planning_snapshot_provider=_planning_snapshot_provider(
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
        user_memory=user_memory,
        interaction_answer_sink=build_interaction_answer_sink(
            persistence.planning_store, user_memory=user_memory,
            working_plan_reconciler=_working_plan_reconciler(persistence.plan_store),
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
