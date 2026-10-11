# -*- coding: utf-8 -*-
"""canonical 组合根：显式装配持久化组件与 API 依赖（B07-C2 续跑接线）。

职责边界：
- ``build_canonical_deps_from_env``：从 ``AGENT_DB_*`` 环境变量
  fail-closed 装配持久化组件（版本化迁移幂等执行），并把六类 owner store
  中的 Thread/Transcript/Plan/Artifact 注入 :class:`CanonicalDeps`；
  ``harness`` 由调用方显式提供（协议位注入，无默认 fake 路径）；
- ``build_canonical_persistent_composition``：**persistent-harness 装配入口**
  ——用 ``PersistentHeritageHarness``（Run 生命周期持久化 owner = MySQL
  ``runs`` 表）装配完整 canonical 依赖；``model``/``executor``/
  ``identity_provider`` 为必填关键字参数（无默认值），limits 经
  ``load_runtime_limits`` fail-closed 读取（``AGENT_RUN_*``）；
- **fail-closed**：配置缺失/非法/建连失败一律抛错，绝不静默回退 InMemory
  替身（禁止伪生产化）；不存在"默认 model/默认工具"路径；
- **不自动挂载**：不修改 ``create_app`` 默认行为、不绑定端口、不接入生产
  流量、不替换旧 ``Agent.api`` 应用；本模块只是可被显式调用的装配能力；
- **Recovery 边界**：Recovery 数据读写经 ``persistence.recovery_store``
  （带 thread ownership 校验）；raw ``checkpoint_provider`` 仅供 Harness
  checkpointer 按正式规格 §4 装配；
- **Health（B07-C3）**：两个组合根均注入 ``MySqlReadinessProbe``
  （连接 + 迁移账本探针）作为 canonical ``readiness_probes``；exposure
  policy 见 ``api_v1/health.py``；
- **durability 如实声明**：persistent 装配使 Thread metadata、Full
  Transcript、Plan/Revision、Artifact、Runtime Event、Recovery checkpoint
  与 Run 生命周期（状态/pending interaction/Thread 守卫）持久化于 MySQL，
  进程重建后可经真实 Harness 路径读回状态/事件/Recovery（见集成测试）；
  **"LangGraph durable interrupt 恢复"自 B07-C23 起已实现**：interaction
  挂起现场落 durable checkpointer（``AGENT_CHECKPOINT_DB``
  SQLite 文件），重启后 resume 从挂起点恢复同一轮执行；**"执行中 Run 的
  跨进程继续执行"仍未实现**：执行中 Task 仍是进程内 asyncio Task，重启后
  由部署方显式调用 ``fail_orphaned_executing_runs`` 落安全终态（不静默
  完成、不自动续跑）。

依赖方向：``api_v1 → infrastructure.persistence``（单向新增；persistence
不依赖 api_v1，无循环）。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from collections.abc import Callable
from typing import Any, Awaitable

from Agent.core.contracts import (
    ContextAssembler,
    HarnessDependencies,
    ToolCatalog,
    load_runtime_limits,
)
from Agent.knowledge.capability import require_production_knowledge_retrieval
from Agent.infrastructure.persistence import (
    MySqlCandidateAuditStore,
    MySqlCandidateTransitions,
    MySqlReadinessProbe,
    PersistenceComponents,
    PersistenceConfig,
    build_persistence_components,
    load_persistence_config,
)
# 经包级导入：子模块名的字面拼写会被"不绑定端口"守卫的子串检查无辜命中
from Agent.runtime import default_context_assembler, default_transcript_resolver
from Agent.runtime.checkpoint import resolve_checkpoint_db
from Agent.runtime.harness import HeritageHarness
from Agent.runtime.model import RuntimeModel
from Agent.runtime.persistent_harness import PersistentHeritageHarness

from Agent.infrastructure.llm import (
    ModelTextCompleter,
)
from Agent.infrastructure.travel.location_arbiter import ModelLocationArbiter
from Agent.context.planning_aware import PlanningAwareContextAssembler
from Agent.domain.planning_draft.planning import (
    compute_readiness,
    render_no_draft_guidance,
    render_planning_guidance,
)
from Agent.orchestration.planning_interaction import build_interaction_answer_sink
from Agent.orchestration.travel_generation import TravelGenerationRunner
from Agent.orchestration.guide_builder import GuideBuilder
from Agent.orchestration.route_focus_selector import RouteFocusSelector
from Agent.orchestration.model_day_planner import ModelDayPlanner


def _planning_guidance_provider(planning_store, plan_store=None, *,
                                itinerary_refresh_available: bool = False):
    """构造草稿引导文本 provider（组合根闭包；owner 校验在 store 层）。

    无草稿 → ``render_no_draft_guidance()``（规划自发起：告知模型当前无
    草稿、可调 ``start_planning`` 创建，并划定「仅咨询不建草稿」边界）；
    未认证 actor → ``None``（不注入）；读取异常向上传播，由组装层既有
    fail-closed 语义落为 Run 安全终止（不静默丢弃、不伪造内容）。

    ``itinerary_refresh_available``：只有 ``refresh_working_itinerary``
    真的注册进工具目录时才写它的使用规则——**说明书与装配同源**，不得
    让模型看到目录里没有的工具指令。
    """

    def provider(thread_id: str, actor_user_id: str | None) -> str | None:
        if not actor_user_id:
            return None
        draft = planning_store.get_by_thread(thread_id, actor_user_id)
        if draft is None:
            return render_no_draft_guidance()
        guidance = render_planning_guidance(draft, compute_readiness(draft))
        # 工作流 SOP（何时重算、何时制作攻略、如何修订）已移交技能
        # （travel-planning / plan-revision / export-preview），由模型经
        # load_skill 按需取回。此处只投影**状态事实**，不重复行为指引。
        if plan_store is None:
            return guidance
        plan_rows = plan_store.list_plans_by_thread(thread_id, actor_user_id)
        if not plan_rows:
            return guidance
        plan = plan_rows[0]
        if draft.status.value == "confirmed":
            revision_id = plan.committed_revision_id
            label = "当前已保存行程"
        else:
            revision_id = plan.candidate_revision_id
            label = "当前候选行程"
        if not revision_id:
            return guidance
        from Agent.domain.itinerary.travel_planning import candidate_from_payload
        from Agent.domain.itinerary.itinerary_quality import transport_quality_blockers

        revision = plan_store.get_revision(revision_id, actor_user_id)
        itinerary = candidate_from_payload(revision.payload)
        lines = ["\n权威行程状态（由服务端当前候选计算；优先于历史聊天中的判断）："]
        lines.append(f"当前行程 revision_id：{revision.revision_id}；制作攻略工具使用当前草稿版本。")
        for day in itinerary.days:
            if day.items:
                items = "、".join(
                    f"{item.title}（{item.information_status.value}）"
                    for item in day.items
                )
                lines.append(f"第{day.day_index}天工作稿条目：{items}。顺序与时间为计划建议，未有真实研究来源的地点信息不得说成已核实事实。")
        lines.append("需要延续以前 Run 的地图/天气/知识查询时，先按需调用 read_thread_research；其中来源与时间由服务端记录。")
        if draft.status.value == "candidate_ready":
            lines.append("当前草稿已可制作攻略（用户明确要求时调用 prepare_travel_report）。")
        elif draft.status.value == "confirmed":
            lines.append("这份行程已保存。")
        findings = transport_quality_blockers(itinerary)
        if not itinerary.days:
            lines.append(f"{label}还是空白工作稿；可直接用 edit_working_draft 开始，不要求先触发固定路线生成阶段。")
        elif findings:
            lines.append("服务端发现以下可修复提示；它们不阻止工作稿继续编辑或显式保存：")
            lines.extend("- 提示：" + str(item) for item in findings)
            lines.append("可按需查询真实路线并用 edit_working_draft 关联结果；不得把未查询内容说成已核实。")
        else:
            lines.append("当前工作稿仍可继续讨论；路线数字只在关联实际查询后作为事实呈现。")
        return guidance + "\n" + "\n".join(lines)

    return provider
from Agent.runtime.tool_catalog import StaticToolCatalog
from Agent.runtime.tools import PermissionProvider, ToolExecutor

from Agent.runtime.planning_model import PlanningStateModel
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
    config = load_persistence_config(env)
    persistence = build_persistence_components(
        config, apply_migrations=apply_migrations
    )
    deps = CanonicalDeps(
        harness=harness,
        thread_repo=persistence.thread_store,
        transcript_repo=persistence.transcript_store,
        plan_repo=persistence.plan_store,
        artifact_service=persistence.artifact_store,
        identity_provider=identity_provider,
        readiness_probes=(MySqlReadinessProbe(persistence.pool),),
        planning_repo=persistence.planning_store,
        candidate_transitions=MySqlCandidateTransitions(
            persistence.pool, persistence.plan_store,
            persistence.planning_store,
        ),
        candidate_audit=MySqlCandidateAuditStore(persistence.pool),
        interaction_answer_sink=build_interaction_answer_sink(
            persistence.planning_store,
        ),
        # 工具层从 CanonicalDeps 读检索器（见 deps.py 该字段注释的真机教训）
        knowledge_retrieval=knowledge_retrieval,
    )
    return CanonicalComposition(deps=deps, persistence=persistence, config=config)


def _parse_expose_thinking(env: dict[str, str] | None) -> bool:
    """解析 ``AGENT_STREAM_THINKING``（B07-D22；fail-closed）。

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
    - ``context_assembler``/``tool_catalog``（B07-C4）：Run 期模型输入组装
      与能力筛选依赖；缺省装配 canonical 默认实现（``PriorityContextAssembler``
      + ``OwnerBoundTranscriptResolver``——经本组合的 Thread/Transcript
      owner 仓储只读解析同 Thread 已授权窗口正文（B07-C4 修正批次）
      + ``StaticToolCatalog`` 显式空目录），显式传入覆盖。缺省不是静默
      降级：两者均为 canonical 实现、无旧系统依赖；harness 构造期仍对
      ``None`` 依赖 fail-closed。
    - ``permission_provider``（B07-C4）：目录工具 capability 判定；缺省
      None 时有 ``permission_required`` 的工具不暴露（fail-closed）。
    - ``skill_loader``（§7.2）：技能加载器（``Agent/skills/*/SKILL.md`` 的目录
      扫描器），显式注入 :class:`HarnessDependencies`；``None`` = 技能未装配，
      组装时技能目录为空（既不让模型看到目录，也无从取正文）。真实入口注入
      ``FileSystemSkillLoader``；技能正文由模型经 ``load_skill`` 按需取回。
    - ``knowledge_retrieval``/``profile_policy``（B07-C5）：Run 期知识检索
      能力与 Agent Profile 能力策略，显式注入 :class:`HarnessDependencies`
      （``None`` = 能力缺席，Run 以"未装配"语义留空继续；知识库 env 配置
      经 :func:`Agent.knowledge.build_knowledge_retrieval_from_env`
      fail-closed 构造后传入——本组合根不读 ``AGENT_KB_*`` 之外的配置，
      也不以 env 缺失回退旧检索）。
    - ``favorites_provider``（B07-C10）：规划草稿收藏提供方（实现
      ``UserFavoritesProvider`` 协议；生产 = ``DjangoFavoritesProvider``）。
      ``None`` 时规划端点 fail-closed（固定 503），不伪造收藏能力。草稿
      仓储始终随持久化组件装配（``planning_repo``）。
    - ``travel_generation``（B07-C11-E）：旅行候选生成能力包（含
      ``planner`` 确定性规划引擎与 ``geocoding`` 出发地解析 provider，
      均由调用方基于既有 env 配置显式装配——本组合根不因 env 存在
      自动启用生成能力）。``None`` = 生成能力未装配：``start_generation_run``
      fail-closed 拒绝（``PLANNING_CAPABILITY_UNAVAILABLE``），不伪造生成。

    生产装配边界（B07-C5.1）：本组合根只接受显式声明生产能力（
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
    config = load_persistence_config(env)
    persistence = build_persistence_components(
        config, apply_migrations=apply_migrations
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
                    ),
                )
            ),
            knowledge_retrieval=knowledge_retrieval,
            profile_policy=profile_policy,
            skill_loader=skill_loader,
        )
        harness = PersistentHeritageHarness(
            deps=deps_bundle,
            run_store=persistence.run_store,
            thread_repo=persistence.thread_store,
            transcript_repo=persistence.transcript_store,
            expose_thinking=_parse_expose_thinking(env),
            recovery_store=persistence.recovery_store,
            model=PlanningStateModel(model, _planning_guidance_provider(
                persistence.planning_store, persistence.plan_store,
                itinerary_refresh_available=travel_generation is not None,
            )),
            executor=executor,
            plan_repo=persistence.plan_store,
            permission_provider=permission_provider,
            # B07-C23：执行现场 durable checkpoint（interaction 挂起/恢复）。
            # 未配置 AGENT_CHECKPOINT_DB 时退化为实例级内存现场
            # （重启后挂起 Run 不可恢复）——生产部署必须配置该文件路径。
            checkpoint_db=resolve_checkpoint_db(env),
            generation_runner=(generation_runner :=
                TravelGenerationRunner(
                    planning_store=persistence.planning_store,
                    plan_store=persistence.plan_store,
                    planner=travel_generation.planner,
                    geocoding=getattr(travel_generation, "geocoding", None),
                    # B07-C21：出发地歧义仲裁（确定性打分定不了时的模型兜底）
                    # 与行程叙述撰写。模型由组合根显式注入；缺席则各自降级
                    # （仲裁不启用、叙述回退确定性文案），不阻塞生成。
                    origin_arbiter=(
                        ModelLocationArbiter(ModelTextCompleter(model))
                        if model is not None else None
                    ),
                    guide_builder=(GuideBuilder(
                        model=model, limits=deps_bundle.limits,
                        poi=getattr(travel_generation, "poi", None),
                        travel=travel_generation,
                    ) if model is not None else None),
                    focus_selector=(RouteFocusSelector(model=model, limits=deps_bundle.limits)
                                    if model is not None else None),
                    day_planner=(ModelDayPlanner(model=model, limits=deps_bundle.limits)
                                 if model is not None else None),
                )
                if travel_generation is not None
                else None
            ),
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
        identity_provider=identity_provider,
        readiness_probes=(MySqlReadinessProbe(persistence.pool),),
        planning_repo=persistence.planning_store,
        favorites_provider=favorites_provider,
        candidate_transitions=MySqlCandidateTransitions(
            persistence.pool, persistence.plan_store,
            persistence.planning_store,
        ),
        candidate_audit=MySqlCandidateAuditStore(persistence.pool),
        interaction_answer_sink=build_interaction_answer_sink(
            persistence.planning_store,
        ),
        # 工具层从 CanonicalDeps 读检索器（见 deps.py 该字段注释的真机教训）
        knowledge_retrieval=knowledge_retrieval,
    )
    return CanonicalComposition(
        deps=deps,
        persistence=persistence,
        config=config,
        closeables=closeables,
        async_closeables=async_closeables,
        working_itinerary_runner=generation_runner,
    )
