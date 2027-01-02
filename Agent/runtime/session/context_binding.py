# -*- coding: utf-8 -*-
"""Run 期上下文组装、知识检索与能力筛选接线。

职责边界：
- Harness 在调用模型前经 ``ContextAssembler`` 组装模型输入：本模块只负责
  构造合法的 ``ContextRequest`` 引用（canonical Thread/Transcript/Plan 引用）
  并调用注入的 assembler；不复制裁剪/预算语义（``AssemblyBudget`` 是唯一
  budget owner）。
- Run 期知识检索按三态执行：检索器未装配或空输入 → evidence 留空继续；
  调用异常或返回结构非法 → Run FAILED（``KNOWLEDGE_DEGRADED`` 固定文案）；
  零命中 → 空 evidence 继续。检索 query 仅由当前 ``user_input`` 构成。
- 模型可见工具集只来自注入的 ``ToolCatalog``，并按 capability 策略过滤
  （available / permission / risk）+ 可选 Agent Profile 白名单交集（只收紧
  不放宽）；被过滤工具不会到达模型，也不会到达 ``ToolExecutor``。

依赖方向：模块级只 import ``Agent.core.contracts``、
``Agent.knowledge.protocols``（检索值对象，守卫登记的 runtime 允许面）
与本包内 model_capabilities/token_estimation/errors/tools/profile；函数内
惰性导入 ``Agent.context`` 属架构守卫登记的 context↔runtime 例外。用户
记忆只经 ``load_user_memory_facts`` 读取，未注入或读取异常时返回空
（增强项降级，不伪造）。

失败语义：组装或筛选的缺失/异常/非法结果统一归一化为
``HarnessRuntimeError``（上下文/工具为 ``VALIDATION_ERROR``、知识检索为
``KNOWLEDGE_DEGRADED``；固定文案、不携带内部异常细节），由 harness 既有
路径落为 Run FAILED，不产生部分 assistant Transcript/Recovery/Plan 写入。
"""

from __future__ import annotations

from typing import Any, Sequence

from pydantic import ValidationError

from Agent.core.contracts import (
    AssemblyBudget,
    ContextOutput,
    ContextRequest,
    ContextAssembler,
    ErrorCode,
    MessageReference,
    ToolCatalog,
    ToolDescriptor,
    RuntimeLimitsConfig,
    TranscriptContextResolver,
    UserMemoryFact,
)
from Agent.knowledge.protocols import (
    KnowledgeEvidence,
    RetrievalMode,
    RetrievalRequest,
    RetrievalResult,
)

from Agent.runtime.execution.errors import HarnessRuntimeError
from Agent.runtime.execution.profile import AgentProfilePolicy
from Agent.runtime.models.model_capabilities import context_reserved_output_tokens
from Agent.runtime.models.token_estimation import resolve_context_budgets
from Agent.runtime.tooling.tool_names import READ_WORKING_DRAFT
from Agent.runtime.tooling.tools import PermissionProvider

__all__ = [
    "CONTEXT_WINDOW_MESSAGES",
    "build_context_request",
    "assemble_run_context",
    "load_user_memory_facts",
    "retrieve_run_knowledge",
    "retrieve_run_knowledge_result",
    "resolve_allowed_tools",
    "prepare_run_binding",
    "default_transcript_resolver",
    "default_context_assembler",
]

# Transcript 引用窗口：与 RecoveryState.recent_message_window 的 [-8:] 语义
# 保持一致（引用进入 Context，完整正文仍无损保留在 Transcript owner）。
CONTEXT_WINDOW_MESSAGES = 8

# 允许暴露给模型的 risk_level 词表；``high`` 需要显式确认交互（当前未
# 实现），未知取值一律按 fail-closed 排除。
_ALLOWED_RISK_LEVELS = frozenset({"low", "medium"})

_ASSEMBLY_FAILURE_MESSAGE = "运行上下文组装失败，运行已安全终止"

_KNOWLEDGE_FAILURE_MESSAGE = "知识检索不可用，运行已安全终止"


def default_transcript_resolver(
    *, thread_repo: Any, transcript_repo: Any
) -> TranscriptContextResolver:
    """canonical 默认 Transcript 内容解析器（组合根缺省装配用）。

    ``OwnerBoundTranscriptResolver`` 经既有 Thread/Transcript owner 仓储
    只读解析显式引用的消息正文；由运行时工厂统一构造，组合根无需直接
    依赖 ``Agent.context`` 包。
    """
    from Agent.context.transcript_resolver import OwnerBoundTranscriptResolver

    return OwnerBoundTranscriptResolver(
        thread_repo=thread_repo, transcript_repo=transcript_repo
    )


def default_context_assembler(
    *, transcript_resolver: TranscriptContextResolver, plan_repo=None
) -> ContextAssembler:
    """canonical 默认组装器（组合根缺省装配用；调用方显式传入覆盖）。

    ``PriorityContextAssembler`` 是服务实现；transcript 内容解析器
    为其构造期必填依赖（缺失即 fail-closed，无"只有 ID 也继续跑"的静默
    降级），由调用方（组合根）显式装配。
    """
    from Agent.context.v1_context import PriorityContextAssembler

    return PriorityContextAssembler(
        system_instruction="", transcript_resolver=transcript_resolver, plan_repo=plan_repo
    )


def _assembly_error() -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=ErrorCode.VALIDATION_ERROR,
        message=_ASSEMBLY_FAILURE_MESSAGE,
    )


def _knowledge_error() -> HarnessRuntimeError:
    return HarnessRuntimeError.from_error(
        code=ErrorCode.KNOWLEDGE_DEGRADED,
        message=_KNOWLEDGE_FAILURE_MESSAGE,
        retryable=True,
    )


def _plan_reference(
    plans: Sequence[Any],
) -> tuple[str | None, str | None]:
    """从归属该 Thread 的 Plan 中确定活跃引用（确定性）。

    多个 Plan 时取 ``plan_id`` 字典序最大——Plan 没有跨实现一致的
    updated_at 投影（MySQL plans 表不持久化时间戳），时间排序不可靠；
    plan_id 排序是确定性且双实现（内存/MySQL）语义一致的策略。
    revision 引用当前工作版本（canonical revision_id，未落稿时为 None）。
    """
    if not plans:
        return None, None
    latest = sorted(plans, key=lambda p: p.plan_id)[-1]
    return latest.plan_id, latest.working_revision_id


def _skill_catalogue(skill_loader: Any | None) -> str:
    """渲染技能目录（Level 1）：每行「名称：描述」，常驻供**模型**选择技能。

    只放 ``name`` 与 ``description``：模型据此决定要不要用某个技能、以及用
    ``load_skill`` 取哪一份正文。这里**不塞正文**（渐进披露：未选中的技能
    正文不得进入模型输入），也**不做关键词匹配**——选择权归模型。

    ``skill_loader`` 缺席（能力未装配）→ 空字符串：不选、不伪造。加载器在
    装配期已校验过全部技能，故此处不吞异常——真出错应当响亮地失败。
    """
    if skill_loader is None:
        return ""
    return "\n".join(
        f"- {meta.name}：{meta.description}" for meta in skill_loader.catalogue()
    )


def build_context_request(
    *,
    thread_id: str,
    actor_user_id: str,
    user_input: str,
    transcript_repo: Any,
    plan_repo: Any | None,
    limits: RuntimeLimitsConfig,
    knowledge_evidence: Sequence[Any] = (),
    skill_loader: Any | None = None,
    memory_facts: Sequence[Any] = (),
    reserved_output_tokens: int | None = None,
) -> ContextRequest:
    """构造 :class:`ContextRequest`（只放合法 canonical 引用）。

    - ``recent_window_refs``：最近 ``CONTEXT_WINDOW_MESSAGES`` 条消息的
      :class:`MessageReference`（ID 引用，不承载正文）。非 canonical 形态的
      message_id（如历史导入数据）不进入 Context（契约拒绝），跳过是确定性
      组装策略——正文仍无损保留在 Transcript owner，不丢失数据。
    - ``plan_id``/``revision_id``：仅来自 ``plan_repo.list_plans_by_thread``
      （owner 与 Thread 一致的查询），跨 Thread/跨 owner 的 Plan 永不进入。
    - ``summary_reference``：bootstrap 只组装引用，不伪造正文；默认持久化
      接线由 ConversationContextModel 从摘要 owner 恢复真实摘要和未覆盖
      原文，替换此处的历史启动切片。
    - ``memory_facts``：由调用方**先异步取回**（``UserMemory.get_facts``）
      再传入——本函数是同步组装器，不在此 await；未注入 user_memory 时传空，
      绝不伪造 fact。
    - ``skill_catalogue``：注入 ``skill_loader`` 时渲染技能目录（各技能的
      name + description），常驻供**模型**选择技能；技能正文由模型经
      ``load_skill`` 取回、由工具结果承载。未注入 → 空，不伪造。
    - ``knowledge_evidence`` 为检索结果（经 :func:`retrieve_run_knowledge`
      产出的合法 evidence，契约层再做一次 isinstance 收窄）。
    - ``budget``：独立的输入启动配额（窗口派生值，见 resolve_context_budgets），不再借用
      Run 累计费用。``reserved_output_tokens`` 为当前模型派生输出预留
      （见 context_reserved_output_tokens），缺省沿用保守 16384；必须与压缩/
      投影层同口径，避免装配预算比窗口策略多出一个预留差。
    - ``actor_user_id``：透传进 :class:`ContextRequest`，作为 transcript
      窗口内容解析（resolver owner 校验）的授权输入（不承载正文）。
    """
    # 装配配额由窗口派生，输出预留与压缩/投影层统一经调用方传入的派生值。
    budget = AssemblyBudget(
        total_tokens=resolve_context_budgets(
            limits.context_window_tokens,
            reserved_output_tokens=reserved_output_tokens).assembly_tokens,
        per_source_tokens={},
    )
    try:
        messages = list(transcript_repo.list_messages(thread_id))
    except HarnessRuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001 — 组装期依赖故障统一 fail-closed
        raise _assembly_error() from exc

    recent_window_refs: list[MessageReference] = []
    for message in messages[-CONTEXT_WINDOW_MESSAGES:]:
        try:
            recent_window_refs.append(
                MessageReference(thread_id=thread_id, message_id=message.message_id)
            )
        except ValidationError:
            # 非标准 message_id：引用不进入 Context（正文仍在 Transcript）。
            continue

    plan_id: str | None = None
    revision_id: str | None = None
    if plan_repo is not None:
        try:
            plans = list(plan_repo.list_plans_by_thread(thread_id, actor_user_id))
        except HarnessRuntimeError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _assembly_error() from exc
        plan_id, revision_id = _plan_reference(plans)

    try:
        return ContextRequest(
            thread_id=thread_id,
            actor_user_id=actor_user_id,
            user_input=user_input,
            recent_window_refs=recent_window_refs,
            plan_id=plan_id,
            revision_id=revision_id,
            skill_catalogue=_skill_catalogue(skill_loader),
            budget=budget,
            knowledge_evidence=list(knowledge_evidence),
            memory_facts=list(memory_facts),
        )
    except ValidationError as exc:
        # 引用经上方构造已保证合法；此处防御请求级 owner 不一致、
        # knowledge_evidence 契约收窄拒绝等（纵深防御）。
        raise _assembly_error() from exc


async def prepare_run_binding(
    *, deps, transcript_repo, plan_repo, permission_provider, model,
    thread_id: str, actor_user_id: str, user_input: str,
    scope=None,
) -> tuple[Any, tuple[str, ...], tuple]:
    """模型调用前必经的上下文组装与能力筛选（内存/持久 harness 共用）。

    依次完成知识检索、用户记忆读取、ContextRequest 构造/上下文组装与
    工具白名单筛选。检索/组装/筛选的失败沿用既有归一化语义：上下文/
    工具异常为 ``VALIDATION_ERROR``、知识检索为 ``KNOWLEDGE_DEGRADED``
    （固定文案、不携带内部异常细节），由 harness 落为 Run FAILED，不产生
    部分 assistant Transcript/Recovery/Plan 写入。
    返回 ``(context, allowed_tools, knowledge_evidence)``，evidence 供调用方
    在组装全部成功后投影 ``sources`` 事件。
    """
    if scope is not None:
        # 调用方只能缩小授权上界；搜索和技能仍由本 Run 的发现记录渐进披露。
        allowed = resolve_allowed_tools(
            tool_catalog=deps.require("tool_catalog"), permission_provider=permission_provider,
            actor_user_id=actor_user_id, profile_policy=deps.profile_policy,
        )
        if scope.get("revision_id") is not None and READ_WORKING_DRAFT not in allowed:
            raise _assembly_error()
        tools = tuple(n for n in allowed if n in scope.get("allowed_tools", ()))
        budget = resolve_context_budgets(
            deps.require("limits").context_window_tokens,
            reserved_output_tokens=context_reserved_output_tokens(model),
        )
        try:
            request = ContextRequest(
                thread_id=thread_id, actor_user_id=actor_user_id, user_input=user_input,
                selected=True, revision_id=scope.get("revision_id"),
                recent_window_refs=[MessageReference(thread_id=thread_id, message_id=m)
                                    for m in scope.get("message_ids", ())],
                skill_catalogue=_skill_catalogue(deps.skill_loader) if "load_skill" in tools else "",
                budget=AssemblyBudget(total_tokens=budget.assembly_tokens, per_source_tokens={}),
            )
        except ValidationError as exc:
            raise _assembly_error() from exc
        context = assemble_run_context(
            context_assembler=deps.require("context_assembler"), request=request)
        if not context.selected:
            raise _assembly_error()
        return context, tools, ()
    knowledge_evidence = await retrieve_run_knowledge(
        knowledge_retrieval=deps.knowledge_retrieval,
        profile_policy=deps.profile_policy,
        user_input=user_input,
        thread_id=thread_id,
        actor_user_id=actor_user_id,
    )
    memory_facts = await load_user_memory_facts(
        user_memory=deps.user_memory, actor_user_id=actor_user_id,
    )
    request = build_context_request(
        thread_id=thread_id,
        actor_user_id=actor_user_id,
        user_input=user_input,
        transcript_repo=transcript_repo,
        plan_repo=plan_repo,
        limits=deps.require("limits"),
        knowledge_evidence=knowledge_evidence,
        skill_loader=deps.skill_loader,
        memory_facts=memory_facts,
        reserved_output_tokens=context_reserved_output_tokens(model),
    )
    context = assemble_run_context(
        context_assembler=deps.require("context_assembler"),
        request=request,
    )
    allowed_tools = resolve_allowed_tools(
        tool_catalog=deps.require("tool_catalog"),
        permission_provider=permission_provider,
        actor_user_id=actor_user_id,
        profile_policy=deps.profile_policy,
    )
    return context, allowed_tools, knowledge_evidence


async def load_user_memory_facts(
    *, user_memory: Any | None, actor_user_id: str | None,
) -> tuple[Any, ...]:
    """取回用户长期记忆 fact（唯一读取入口）。

    - 未装配 ``user_memory`` → 空（不伪造）；
    - 缺执行身份 → 空（无主体就没有记忆）；
    - store 读取异常 → 空：记忆是**增强项**，其故障不得让 Run 失败
      （与知识检索的 KNOWLEDGE_DEGRADED 语义不同——检索是事实来源，
      记忆只是偏好提示）。
    """
    if user_memory is None or not actor_user_id or not actor_user_id.strip():
        return ()
    try:
        facts = await user_memory.get_facts(actor_user_id)
        # 记忆是可选增强。隔离异常条目，保留同批合法偏好及其顺序。
        return tuple(fact for fact in facts
                     if isinstance(fact, UserMemoryFact) and fact.can_recall_for(actor_user_id))
    except Exception:  # noqa: BLE001 — 增强项降级为"无记忆"
        return ()


async def retrieve_run_knowledge_result(
    *,
    knowledge_retrieval: Any | None,
    profile_policy: AgentProfilePolicy | None,
    user_input: str,
    thread_id: str,
    actor_user_id: str | None,
    top_k: int = RetrievalRequest.top_k,
) -> RetrievalResult | None:
    """Run 期知识检索（三态失败语义的唯一实现点）。

    - 三态①：检索器未装配（None）→ 空 evidence（Run 正常继续，对齐其他
      能力域"显式留空"语义）；Profile 策略启用知识检索但检索器缺席 →
      升级为三态② fail-closed（不得静默以无知识状态回答）；
    - 检索 query 仅由当前 ``user_input``（strip 后）构成，不含历史/
      cookie/认证对象/Recovery State；空输入跳过检索（空 evidence）；
    - 三态②：调用异常、返回非 ``RetrievalResult``、evidence 结构非法
      （非 ``KnowledgeEvidence``/空 heritage_id/分数错序/重复项）→
      ``KNOWLEDGE_DEGRADED`` 固定文案，由 harness 既有路径落 Run FAILED；
    - 三态③：零命中或仅未授权 scope → 空 evidence 继续；
    - 降级结果（``status=degraded``）带剩余可用 evidence 时注入剩余并
      继续（不伪装完整成功，也不因降级拒绝可用 evidence）。
    """
    if profile_policy is not None and not isinstance(
        profile_policy, AgentProfilePolicy
    ):
        raise _knowledge_error()
    policy_requires_knowledge = (
        profile_policy is not None and profile_policy.knowledge_retrieval_enabled
    )
    if knowledge_retrieval is None:
        if policy_requires_knowledge:
            raise _knowledge_error()
        return None
    # Profile 策略是检索的开关：显式关闭（如 default 工作台档）时跳过装配期
    # 检索。知识问答的来源由检索工具路径投影（执行内核的 RAG 工具
    # sources 投影）；否则任意消息都会以原话做向量检索并投影弱相关来源。
    if profile_policy is not None and not policy_requires_knowledge:
        return None
    query = user_input.strip()
    if not query:
        return None
    try:
        result = await knowledge_retrieval.retrieve(
            RetrievalRequest(
                query=query,
                top_k=top_k,
                mode=RetrievalMode.VECTOR,
                thread_id=thread_id,
                user_id=actor_user_id,
            )
        )
    except HarnessRuntimeError as exc:
        # 仅幂等透传知识域自身信号；其余 code（异常实现/依赖层混入）一并
        # 归一化为 KNOWLEDGE_DEGRADED 固定文案，避免错误语义混乱与泄漏。
        if exc.code is not ErrorCode.KNOWLEDGE_DEGRADED:
            raise _knowledge_error() from exc
        raise
    except Exception as exc:  # noqa: BLE001 — 检索期依赖故障统一 fail-closed
        raise _knowledge_error() from exc
    if not isinstance(result, RetrievalResult):
        raise _knowledge_error()
    evidence = list(result.evidence)
    seen: set[tuple[str | None, str]] = set()
    previous_score: float | None = None
    for item in evidence:
        if not isinstance(item, KnowledgeEvidence) or item.heritage_id == "":
            raise _knowledge_error()
        if previous_score is not None and item.score > previous_score:
            raise _knowledge_error()  # 约定按 score 降序；错序即结构非法
        previous_score = item.score
        key = (item.heritage_id, item.content)
        if key in seen:
            raise _knowledge_error()  # 重复 evidence 不注入
        seen.add(key)
    return result



async def retrieve_run_knowledge(
    *, knowledge_retrieval: Any | None,
    profile_policy: AgentProfilePolicy | None,
    user_input: str,
    thread_id: str,
    actor_user_id: str | None,
) -> tuple[KnowledgeEvidence, ...]:
    """兼容入口：仅返回 evidence 元组；需要主体匹配反馈时用 result 版本。"""
    result = await retrieve_run_knowledge_result(
        knowledge_retrieval=knowledge_retrieval,
        profile_policy=profile_policy,
        user_input=user_input,
        thread_id=thread_id,
        actor_user_id=actor_user_id,
    )
    return tuple(result.evidence) if result is not None else ()


def assemble_run_context(
    *,
    context_assembler: ContextAssembler,
    request: ContextRequest,
) -> ContextOutput:
    """调用注入的 assembler 并校验输出形态（缺失/异常/非法结果均 fail-closed）。"""
    try:
        output = context_assembler.assemble(request)
    except HarnessRuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _assembly_error() from exc
    if not isinstance(output, ContextOutput):
        raise _assembly_error()
    if output.thread_id != request.thread_id:
        raise _assembly_error()
    return output


def resolve_allowed_tools(
    *,
    tool_catalog: ToolCatalog,
    permission_provider: PermissionProvider | None,
    actor_user_id: str | None,
    profile_policy: AgentProfilePolicy | None = None,
) -> tuple[str, ...]:
    """从目录解析本次运行允许暴露给模型的工具名集合（确定性排序）。

    capability 策略（fail-closed）：
    - ``available=False`` 不暴露；
    - ``permission_required`` 未通过 ``PermissionProvider`` 判定不暴露
      （provider 未注入时，有权限要求的工具一律不暴露——与 executor 的
      授权语义一致）；
    - ``risk_level`` 不在 ``{"low", "medium"}`` 不暴露（高风险确认交互
      未实现，无法安全确认）；
    - ``profile_policy``：非 None 时必须是 :class:`AgentProfilePolicy`；
      ``permitted_tool_names`` 非 None 时与上述过滤结果取交集——**白名单
      只收紧不放宽**，``None`` 表示不收紧。
    被过滤工具不会出现在 ``ModelRequest.allowed_tools``，也不会被调度到
    ``ToolExecutor``。目录返回非法结果（非描述符/名字重复）统一 fail-closed。
    """
    if profile_policy is not None and not isinstance(
        profile_policy, AgentProfilePolicy
    ):
        raise _assembly_error()
    try:
        descriptors = list(tool_catalog.list_tools())
    except HarnessRuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _assembly_error() from exc

    allowed: list[str] = []
    seen: set[str] = set()
    for entry in descriptors:
        # 延迟加载：``StaticToolCatalog.list_tools`` 对 deferred 工具只给
        # **名字**（完整描述符经 ``catalog.get`` 按需取），非延迟工具给
        # 描述符——两种形态在这里归一后再走统一过滤。
        if isinstance(entry, str):
            descriptor = tool_catalog.get(entry)
            if descriptor is None:
                # 名字在目录缺席＝目录与延迟名单脱节，fail-closed 不猜。
                raise _assembly_error()
        else:
            descriptor = entry
        if not isinstance(descriptor, ToolDescriptor):
            raise _assembly_error()
        if descriptor.name in seen:
            raise _assembly_error()
        seen.add(descriptor.name)
        if not descriptor.available:
            continue
        if descriptor.permission_required is not None:
            granted = (
                permission_provider is not None
                and permission_provider.has_permission(
                    actor_user_id, descriptor.permission_required
                )
            )
            if not granted:
                continue
        if descriptor.risk_level not in _ALLOWED_RISK_LEVELS:
            continue
        allowed.append(descriptor.name)
    if profile_policy is not None and profile_policy.permitted_tool_names is not None:
        permitted = profile_policy.permitted_tool_names
        allowed = [name for name in allowed if name in permitted]
    return tuple(sorted(allowed))
