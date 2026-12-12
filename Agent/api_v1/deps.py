# -*- coding: utf-8 -*-
"""Canonical API 依赖注入（B06；B07-C1 增加身份验证能力）。

通过显式 ``CanonicalDeps`` 注入领域服务（Harness、repository、domain service）
与身份验证能力（``IdentityProvider``），不使用 ContextVar、全局可变 conversation
owner 或 HTTP request 传递领域服务。新 API 只依赖 core/contracts、threads、
runtime、domain 稳定接口；不 import 旧业务模块（Agent.agent / Agent.api /
Agent.memory / 旧 tools / 旧 services / 旧 router），也不复用旧
``api.session_dependencies``（B07-C1 起认证由注入的 provider 承担）。

``identity_provider`` 为必填且无默认值：未显式选择身份验证能力的 app 在构造期
即失败（fail-closed），不存在"默认放行"或"默认占位身份"路径。

类型注解（B07-C2 续跑修正）为协议而非具体实现：任何满足协议的实现
（InMemory 测试替身、MySQL 持久化 store 等）都可注入——运行时仍为
duck-typing，不引入 isinstance 强校验。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Tuple

from Agent.domain.plan_artifacts.artifact import ArtifactService
from Agent.domain.plan_artifacts.plan import PlanRepository
from Agent.runtime.harness import HeritageHarness
from Agent.threads.repository import ThreadRepository, TranscriptRepository

from .auth import IdentityProvider

if TYPE_CHECKING:
    from Agent.orchestration.knowledge_answer import KnowledgeAnswerService

__all__ = ["CanonicalDeps"]


@dataclass(frozen=True)
class CanonicalDeps:
    """Canonical API 的显式依赖集合（协议类型；实现经组合根注入）。

    ``readiness_probes``（B07-C3）：声明该装配 readiness 依赖的探针集合
    （协议见 ``api_v1/health.py``；生产持久化装配注入 MySQL 探针）。默认
    空 tuple 保持向后兼容——InMemory 测试装配无声明依赖，readiness 如实
    ready（空 checks）。

    ``planning_repo``/``favorites_provider``（B07-C10）：交互式非遗旅行
    规划的草稿仓储与收藏提供方。默认 ``None`` 保持向后兼容——未装配
    规划能力的 app 上，planning 端点统一 fail-closed（固定 503 文案），
    不存在"无收藏也能伪造草稿"的静默降级路径。
    """

    harness: HeritageHarness
    thread_repo: ThreadRepository
    transcript_repo: TranscriptRepository
    plan_repo: PlanRepository
    artifact_service: ArtifactService
    identity_provider: IdentityProvider
    readiness_probes: Tuple = ()
    planning_repo: Any = None
    favorites_provider: Any = None
    # 候选确认/废弃跨仓储事务协调器（B07-C12.1）。默认 None 保持向后兼容：
    # 未装配时候选端点按需以内存协调器构造（内置仓储均满足联合锁前提）。
    candidate_transitions: Any = None
    # finalize 联动渲染器注入位（B07-C14）。默认 None 保持向后兼容：
    # 两候选协调器构造时对 None 统一缺省构造 ``HtmlReportRenderer``
    # （单点缺省规则）；本字段仅供组合根/测试显式传递（如注入失败替身）。
    report_renderer: Any = None
    # 候选裁决审计 store（B07-C16 D-5；append-only）。默认 None 保持
    # 向后兼容：未装配时候选动作端点跳过审计写入（裁决权威事实仍以
    # plan/revision 行为准）；组合根负责按装配注入内存/MySQL 实现。
    candidate_audit: Any = None
    # 交互答案的规划落库处理器（B07-C28）。签名
    # ``async (harness, run_id, answer, actor) -> None``。默认 None 保持
    # 向后兼容——未装配时 resume 端点跳过该步，草稿写入回退为模型自行
    # 调用 update_draft（即此前行为，不会更差）。
    interaction_answer_sink: Any = None
    # 项目卡答案的 resume 前语义校验器（2026-11-08）。签名
    # ``async (harness, run_id, answer, actor, *, answers=None) -> None``；
    # 非法/互斥冲突抛 HarnessRuntimeError(VALIDATION_ERROR)，Run 保持挂起。
    interaction_answer_validator: Any = None
    # 已发布知识语料检索器（B07-C17）。同一实例也注入 HarnessDependencies
    # （供 Run 期上下文组装）：**工具层从本字段读**（RAG 工具的
    # ``search_heritage_knowledge`` 经此取检索器），harness 从自己的依赖包读。
    # 默认 None 保持向后兼容 = 知识能力未装配（工具如实返回
    # KNOWLEDGE_DEGRADED，不伪造空结果）。
    #
    # 真机教训：本字段曾缺失，而 RAG 工具按 ``composition.deps.knowledge_retrieval``
    # 取值——``CanonicalComposition.deps`` 正是本类型（不是 HarnessDependencies），
    # 于是 ``getattr`` 恒取到 None，**知识检索在真机上永远不可用**；测试因为用
    # HarnessDependencies 形状的替身而全绿。守卫见
    # ``test_knowledge_capability.py::test_rag_tool_reads_retrieval_from_canonical_deps``。
    knowledge_retrieval: Any = None
    report_service: Any = None  # C71 domain-specific delivery service, no HTTP ownership
    # 工作稿读模型的地点归属来源（P0）：生产组合根必须注入，否则
    # GET /threads/{id}/working-plan 退回结构性身份假设，return_day 会与
    # 报告 compose 用已核实城市算出的返程不一致。默认 None 仅保测试兼容。
    research_store: Any = None
    # 与运行期同一个展示开关；关闭时历史投影也不返回思考文本。
    show_thinking: bool = False
    knowledge_answer: KnowledgeAnswerService | None = None
