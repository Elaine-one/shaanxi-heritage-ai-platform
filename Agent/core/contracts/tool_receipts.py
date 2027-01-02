# -*- coding: utf-8 -*-
"""工作稿编辑回执的结构化契约。

两层形态：
- :class:`EditReceipt`——工具层生产、随 ``ToolResult`` 携带的结构化结果
  （成功在 ``content["edit_receipt"]``，失败在 ``details["edit_receipt"]``）。
  目标如何从参数提取、失败如何分类由领域层（domain/planning_draft/
  edit_outcome.py）负责，工具只按领域语义填写。
- :class:`EditRoundFact`——内核回执账本在结算期构建的单调用事实：
  结构化回执优先，缺失时由账本兜底推导，随后整批交给领域 reducer
  推演 ``working_receipts``。内核只做存/取/交 reducer，不含领域规则。

依赖方向：本模块只依赖 std/pydantic；domain 与 runtime 均可消费。
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

#: 工具回执中结构化编辑结果的键（content 与 details 共用同一键名）。
EDIT_RECEIPT_KEY = "edit_receipt"


class EditReceipt(BaseModel):
    """单次编辑调用的结构化结果声明（工具 → 内核，只读）。

    - ``targets``：本次调用声明的稳定目标标识（``day:N`` / ``activity:ID`` /
      ``tool:name``），与内核既有的目标提取口径一致；
    - ``failure_targets``：失败时进入未消解失败跟踪的目标（可窄于
      ``targets``，如无效 activity_id 降级为 ``tool:name`` 工具级跟踪）；
    - ``covers_targets``：成功时证明被覆盖的目标（整日替换覆盖的日期，
      可消解该日内的局部失败）；
    - ``error_code``：领域错误码（domain ``EditErrorCode`` 值），中文文案
      只留给模型展示，不参与内核判定；
    - ``requirement_version``：信息性声明（成功回执的需求版本快照）——
      内核/reducer 判定不读取（版本对齐走 ``content["requirements_version"]``），
      仅供审计与后续端口消费。
    """

    model_config = ConfigDict(frozen=True)

    targets: tuple[str, ...] = ()
    failure_targets: tuple[str, ...] = ()
    covers_targets: tuple[str, ...] = ()
    error_code: str | None = None
    requirement_version: int | None = None

    def to_payload(self) -> dict[str, Any]:
        """回执 → JSON 兼容 dict（随 ToolResult content/details 携带）。"""
        return {
            "targets": list(self.targets),
            "failure_targets": list(self.failure_targets),
            "covers_targets": list(self.covers_targets),
            "error_code": self.error_code,
            "requirement_version": self.requirement_version,
        }


class EditRoundFact(BaseModel):
    """一轮工具批中单个调用的结算事实（账本 → 领域 reducer）。

    结构化字段外只附带 reducer 推演 ``working_receipts`` 所需的最小结果
    视图（``revision_id`` / ``error_text`` / ``content``）——这些是内核
    结算语义的输入，不属于领域规则本身。回执的 ``requirement_version``
    为信息性声明，不在事实层重复（判定只读 content 的版本字段）。
    """

    model_config = ConfigDict(frozen=True)

    call_id: str
    tool: str
    ok: bool
    targets: tuple[str, ...] = ()
    failure_targets: tuple[str, ...] = ()
    covers_targets: tuple[str, ...] = ()
    error_code: str | None = None
    #: 成功回执携带的工作版本标识（content["working_revision_id"]）。
    revision_id: str | None = None
    #: 失败说明文本（沿用内核既有口径：error_message or error_code，截断 300）。
    error_text: str = ""
    #: 工具结果 content 的只读视图（reducer 据此读取 delivery/version 等）。
    content: dict[str, Any] = Field(default_factory=dict)
