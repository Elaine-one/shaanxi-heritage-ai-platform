# -*- coding: utf-8 -*-
"""Canonical API 的显式依赖注入容器。

通过 ``CanonicalDeps`` 注入领域服务（Harness、repository、domain service）
与身份验证能力（``IdentityProvider``），不使用 ContextVar、全局可变
conversation owner 或 HTTP request 传递领域服务。API 只依赖 core/contracts、
threads、runtime、domain、orchestration 稳定接口。

``identity_provider`` 为必填且无默认值：未显式选择身份验证能力的 app 在
构造期即失败（fail-closed），不存在"默认放行"或"默认占位身份"路径。

类型注解为协议而非具体实现：满足协议的实现（内存测试替身、MySQL 持久化
store 等）都可注入；运行时仍为 duck-typing，不引入 isinstance 强校验。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Tuple

from Agent.domain.plan_artifacts.artifact import ArtifactService
from Agent.domain.plan_artifacts.plan import PlanRepository
from Agent.runtime.execution.harness import HeritageHarness
from Agent.threads.repository import ThreadRepository, TranscriptRepository

from .auth import IdentityProvider

if TYPE_CHECKING:
    from Agent.orchestration.knowledge_answer import KnowledgeAnswerService

__all__ = ["CanonicalDeps"]


@dataclass(frozen=True)
class CanonicalDeps:
    """Canonical API 的显式依赖集合（协议类型；实现经组合根注入）。

    ``readiness_probes``：声明该装配 readiness 依赖的探针集合（协议见
    ``api_v1/health.py``；生产持久化装配注入 MySQL 探针）。默认空 tuple
    表示无声明依赖，readiness 如实 ready（空 checks）。

    ``planning_repo``/``favorites_provider``：交互式非遗旅行规划的草稿
    仓储与收藏提供方。默认 ``None`` 表示规划能力未装配——planning 端点
    统一 fail-closed（固定 503 文案），不存在"无收藏也能伪造草稿"的静默
    降级路径。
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
    # 用户长期记忆（UserMemory 协议）。规划工具对已验证的 Ask 用户偏好
    # 按既有 profile 策略写入；默认 None 表示未装配，不影响草稿写入。
    user_memory: Any = None
    # 交互答案的规划落库处理器。签名
    # ``async (harness, run_id, answer, actor) -> None``。默认 None 时 resume
    # 端点跳过该步，草稿写入回退为模型自行调用 update_draft。
    interaction_answer_sink: Any = None
    # 项目卡答案的 resume 前语义校验器。签名
    # ``async (harness, run_id, answer, actor, *, answers=None) -> None``；
    # 非法/互斥冲突抛 HarnessRuntimeError(VALIDATION_ERROR)，Run 保持挂起。
    interaction_answer_validator: Any = None
    # 已发布知识语料检索器。同一实例也注入 HarnessDependencies（供 Run 期
    # 上下文组装）：工具层从本字段读（RAG 工具的 search_heritage_knowledge
    # 经此取检索器），harness 从自己的依赖包读。默认 None = 知识能力未
    # 装配（工具如实返回 KNOWLEDGE_DEGRADED，不伪造空结果）。
    #
    # 两处依赖形状不同（本容器 vs HarnessDependencies），装配时两处都要注入。
    knowledge_retrieval: Any = None
    report_service: Any = None  # 报告交付服务；HTTP 报告路由与工具共用
    # 工作稿读模型的地点归属来源：生产组合根必须注入，否则
    # GET /threads/{id}/working-plan 退回结构性身份假设，return_day 会与
    # 报告 compose 用已核实城市算出的返程不一致。默认 None 仅保测试兼容。
    research_store: Any = None
    # 与运行期同一个展示开关；关闭时历史投影也不返回思考文本。
    show_thinking: bool = False
    knowledge_answer: KnowledgeAnswerService | None = None
