# -*- coding: utf-8 -*-
"""Agent Profile 能力策略（B07-C5；正式规格 §7.3）。

``AgentProfilePolicy`` 是 Run 期能力策略的显式构造依赖（经
``HarnessDependencies.profile_policy`` 注入），仅做后端可注入配置：

- ``permitted_tool_names`` 是**收紧不是放宽**：模型可见工具集 = 既有
  capability 过滤结果 ∩ 白名单；``None`` 表示不按白名单收紧（默认能力
  不变），``frozenset()`` 表示白名单为空（不暴露任何工具）——两者语义
  不同，后者用于"纯知识问答"型 Profile；
- ``knowledge_retrieval_enabled=True`` 而检索器未装配 → Run 期 fail-closed
  （接线层实现），不得静默以无知识状态回答；
- 不建立前端入口、第二套运行时/数据库/认证；新增 Profile 不得放宽其他
  Profile 或默认路径的权限。

v1.0 内置两档工厂：通用工作台助手（不收紧）与受限非遗问答（空工具集 +
仅知识检索）。
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "AgentProfilePolicy",
    "DEFAULT_WORKBENCH_PROFILE_ID",
    "HERITAGE_QA_PROFILE_ID",
    "default_workbench_policy",
    "heritage_qa_policy",
]

DEFAULT_WORKBENCH_PROFILE_ID = "workbench-default"
HERITAGE_QA_PROFILE_ID = "heritage-qa"


@dataclass(frozen=True)
class AgentProfilePolicy:
    """Run 期 Agent Profile 能力策略（白名单制，只收紧不放宽）。"""

    profile_id: str
    permitted_tool_names: frozenset[str] | None = None
    knowledge_retrieval_enabled: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.profile_id, str) or not self.profile_id.strip():
            raise ValueError("profile_id 不得为空")
        object.__setattr__(
            self,
            "permitted_tool_names",
            None
            if self.permitted_tool_names is None
            else frozenset(self.permitted_tool_names),
        )


def default_workbench_policy() -> AgentProfilePolicy:
    """通用工作台助手：不收紧既有默认能力，知识检索不强制。"""
    return AgentProfilePolicy(
        profile_id=DEFAULT_WORKBENCH_PROFILE_ID,
        permitted_tool_names=None,
        knowledge_retrieval_enabled=False,
    )


def heritage_qa_policy() -> AgentProfilePolicy:
    """受限非遗问答：空工具白名单（不暴露任何工具）+ 仅知识检索。"""
    return AgentProfilePolicy(
        profile_id=HERITAGE_QA_PROFILE_ID,
        permitted_tool_names=frozenset(),
        knowledge_retrieval_enabled=True,
    )
