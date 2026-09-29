# -*- coding: utf-8 -*-
"""v1.0 Built-in Skill 契约与渐进披露（决策 D-20 / 正式规格 §7.2）。

- 轻量 project-owned、versioned Built-in Skill：applicability criteria、
  instruction、permitted tools、output/interaction rule；
- ``SkillLoader`` 选择最小 active set；inactive skill 指令不得进入 model
  prompt（P-CONTEXT-01 目标）；
- v1.0 仅四类 Skill：travel-planning、plan-revision、heritage-knowledge、
  export-preview；不做 marketplace / 用户安装 / 任意脚本（D-20）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    model_validator,
)

from Agent.core.contracts.protocols import freeze_immutable_value, unfreeze_json

__all__ = [
    "BuiltinSkill",
    "SkillSelection",
    "SkillLoader",
    "InMemorySkillLoader",
]


class BuiltinSkill(BaseModel):
    """一个 versioned Built-in Skill 的不可变 descriptor（permitted_tools 递归冻结）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    version: str = Field(min_length=1, description="语义化版本，如 '1.0.0'")
    applicability: str = Field(min_length=1, description="适用条件（供 loader 判定）")
    instruction: str = Field(min_length=1, description="渐进披露的完整指令")
    permitted_tools: list[str] = Field(default_factory=list)
    output_rule: str = Field(default="", description="输出/交互约束")

    @model_validator(mode="after")
    def _freeze_permitted_tools(self) -> "BuiltinSkill":
        object.__setattr__(
            self, "permitted_tools",
            freeze_immutable_value(self.permitted_tools),
        )
        return self

    @field_serializer("permitted_tools", when_used="json")
    def _ser_tools(self, value: Any) -> Any:
        return unfreeze_json(value)


@dataclass(frozen=True)
class SkillSelection:
    """按适用条件选出的最小 active set（构造时冻结为 tuple，稳定排序）。"""

    active: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        object.__setattr__(self, "active", tuple(self.active))

    @property
    def refs(self) -> list[str]:
        return sorted(self.active)


@runtime_checkable
class SkillLoader(Protocol):
    """Skill 选择协议：只选最小 active set，inactive 不进入 prompt。"""

    def list_skills(self) -> list[BuiltinSkill]:
        """返回全部注册 skill（稳定顺序）。"""
        ...  # pragma: no cover

    def load(self, name: str) -> BuiltinSkill | None:
        """按名称取 skill；不存在返回 None。"""
        ...  # pragma: no cover

    def select(self, user_input: str, thread_id: str | None = None) -> SkillSelection:
        """按适用条件选择最小 active set（确定性、稳定排序）。"""
        ...  # pragma: no cover


class InMemorySkillLoader(SkillLoader):
    """内置四类 Skill 的内存实现（D-20：travel-planning/plan-revision/
    heritage-knowledge/export-preview）。"""

    DEFAULT_MANIFEST: tuple[BuiltinSkill, ...] = (
        BuiltinSkill(
            name="travel-planning", version="1.0.0",
            applicability="规划/路线/行程",
            instruction="按用户出发地、天数、偏好规划非遗旅游行程；使用规划工具。",
            permitted_tools=["route_preview", "plan_edit", "heritage_search"],
            output_rule="输出结构化行程草稿，供预览/审批。",
        ),
        BuiltinSkill(
            name="plan-revision", version="1.0.0",
            applicability="修改/调整/更换计划",
            instruction="对候选修订执行 preview/approve/reject/commit；提交前需确认。",
            permitted_tools=["plan_edit"],
            output_rule="不直接覆盖已提交修订；以候选修订呈现。",
        ),
        BuiltinSkill(
            name="heritage-knowledge", version="1.0.0",
            applicability="非遗知识问答/推荐",
            instruction="使用知识检索 evidence 回答；引用来源，不臆造。",
            permitted_tools=["heritage_search"],
            output_rule="回答须带 evidence 引用。",
        ),
        BuiltinSkill(
            name="export-preview", version="1.0.0",
            applicability="导出/预览/PDF",
            instruction="按修订生成 PDF/HTML artifact；预览需授权。",
            permitted_tools=[],
            output_rule="artifact 状态须可追溯。",
        ),
    )

    def __init__(self, manifest: tuple[BuiltinSkill, ...] = DEFAULT_MANIFEST) -> None:
        self._manifest = tuple(manifest)

    def list_skills(self) -> list[BuiltinSkill]:
        return sorted(self._manifest, key=lambda s: s.name)

    def load(self, name: str) -> BuiltinSkill | None:
        for skill in self._manifest:
            if skill.name == name:
                return skill
        return None

    def select(self, user_input: str, thread_id: str | None = None) -> SkillSelection:
        # 最小适用判定：applicability 任一关键词命中即激活（确定性、稳定排序）。
        active = [
            skill.name for skill in self._manifest
            if any(keyword in user_input for keyword in skill.applicability.split("/"))
        ]
        return SkillSelection(active=sorted(active))
