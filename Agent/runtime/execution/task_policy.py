"""Domain-neutral task limits and authoritative completion, injected by composition."""
from dataclasses import dataclass
from collections.abc import Mapping
from typing import Any
from typing import Protocol
from Agent.core.contracts.immutable import freeze_immutable_value


@dataclass(frozen=True)
class TaskContract:
    key: str
    token_budget: int
    model_steps: int
    tool_rounds: int
    wall_seconds: int
    reserve_tokens: int
    reserve_steps: int
    reserve_seconds: int
    output_tokens: int
    pending_instruction: str
    status: str = "pending"  # pending / blocked / complete / partial / needs_decision / failed
    summary: str = ""
    operation_id: str | None = None
    input_state: Mapping[str, Any] | None = None
    #: 本任务阶段允许暴露给模型的工具名（空 = 不额外收窄）。
    #: 报告任务与规划轮共享工具面时，模型会越过阶段边界（在报告里改稿、
    #: 查地图），触发 superseded 循环和 token 空转；阶段工具面必须由任务声明。
    allowed_tools: tuple[str, ...] = ()
    # ── 任务域声明（内核只消费声明，不内联领域特判）──
    #: 上下文引导模式："planning"（规划引导注入，默认）| "none"（报告等
    #: 任务抑制规划 guidance）。消费方 planning_model 按"非 planning 即
    #: 抑制"处理。
    guidance_mode: str = "planning"
    #: 正文/保存调用被单步输出上限截断时，是否允许任务内压缩重试
    #: （替代内核 ``task.key == "report"`` 特判）。
    retry_on_truncation: bool = False
    #: 截断重试声明族（retry_on_truncation 任务的配套文案）：
    #: 最终必须完整调用的保存工具；截断的是其他工具时的领域尾句；
    #: 保存调用本身被截断的领域说明；无工具调用的正文截断续写说明。
    truncation_save_tool: str = ""
    truncation_tool_note: str = ""
    truncation_note: str = ""
    truncation_resume_note: str = ""
    #: 任务收尾预留注记（进入收尾三件事的域文案；空 = 内核通用兜底）。
    finalization_instruction: str = ""
    #: 任务墙钟收尾的用户可见文案（非保存态停机说明；空 = 内核任务无关
    #: 通用口径。消费方见 policies.notes._wall_clock_gate_note；预算收尾
    #: 注记是独立的结构文案，不在本字段内）。
    wall_clock_note: str = ""
    #: 任务激活注记前缀（内核任务注记 = 前缀 + pending_instruction；
    #: 空串在消费方回退任务无关通用前缀，不拼领域词）。
    activation_note_prefix: str = ""
    # 任务可使用当前规划段的剩余额度，仍受本任务增量上限约束。
    share_planning_budget: bool = False

    def __post_init__(self):
        if self.input_state is not None:
            object.__setattr__(self, "input_state", freeze_immutable_value(dict(self.input_state)))


SAVED_TASK_STATUSES = frozenset({"complete", "partial", "needs_decision"})


def task_saved_before_provider_failure(
        task: TaskContract | None, error: Exception, *,
        has_pending_work: bool = False) -> bool:
    """保存成功后的模型服务故障，才允许沿用已保存业务结果。

    仅靠“task 状态是 complete”不够：必须是报告操作已有 operation_id 和
    来源 revision（publish 已按该来源做 CAS），且没有待执行工具/待结算
    批次（失败只发生在最后的非必要回复阶段）。其他错误、来源缺失或仍有
    必要工作时一律按真实失败处理。
    """
    if task is None or task.status not in SAVED_TASK_STATUSES:
        return False
    if has_pending_work or not task.operation_id:
        return False
    source_revision_id = (task.input_state or {}).get("source_revision_id")
    artifact_id = (task.input_state or {}).get("result_artifact_id")
    if not source_revision_id or not artifact_id:
        return False
    code = getattr(getattr(error, "code", None), "value", None)
    if code is None:
        code = str(getattr(error, "code", "") or "")
    if code == "MODEL_PROVIDER_UNAVAILABLE":
        return True
    if code == "RUN_LIMIT_EXCEEDED":
        details = getattr(getattr(error, "error", None), "details", None)
        return isinstance(details, Mapping) and (
            details.get("reason") == "wall_clock_deadline")
    return False



def task_terminal_content(task: TaskContract, model_content: str) -> str:
    """报告任务的终态可见正文：任务状态与持久化产物是唯一事实来源。

    完整保存（``complete``）保留模型自然终答；其余状态在保留正文的同时
    追加任务摘要（该摘要由真实操作/报告产物状态派生）。不解析模型措辞
    猜测操作结果：非完整状态即使正文声称“已保存”，也由摘要说明真实状态。
    """
    summary = str(task.summary or "").strip()
    visible = str(model_content or "").strip()
    if not visible:
        return summary
    if task.status == "complete":
        return visible
    if summary and summary not in visible:
        return f"{visible}\n\n{summary}"
    return visible


def visible_claim_correction(text: str, receipts: Mapping[str, Any] | None = None) -> str | None:
    """回执驱动的行程写入状态说明；不解析模型自然语言判断操作结果。

    只有真实行程编辑回执（未消解失败/最后一次写入失败）才追加事实说明。
    没有行程写入回执时返回 ``None``：报告生成等其它操作的成功/失败由
    报告任务状态与产物状态独立表达，不能用正文措辞或跨操作否定推断。
    """
    visible = str(text or "")
    if not visible.strip():
        return None
    data = receipts if isinstance(receipts, Mapping) else {}
    unresolved = data.get("unresolved_edit_failures") or []
    if isinstance(unresolved, (list, tuple)):
        unresolved = [item for item in unresolved
                      if isinstance(item, Mapping) and not item.get("stale")]
    if isinstance(unresolved, (list, tuple)) and unresolved:
        return ("（系统核对：本轮有部分行程修改未成功保存，当前行程不包含这些未保存的改动；"
                "若上文提到“已保存”，仅指已成功落稿的部分，请以实际保存的版本为准。）")
    if data.get("write_status") == "failed":
        return ("（系统核对：本轮最后一次行程修改未保存成功，"
                "当前行程仍以最近一次成功保存的版本为准。）")
    return None


class TaskPolicy(Protocol):
    def current(self, *, run_id: str, thread_id: str, actor_user_id: str, execution_context) -> TaskContract | None: ...
    def activate_run(self, *, run_id: str, thread_id: str, actor_user_id: str,
                     execution_token: str, execution_context) -> None: ...
    def rebind_open_operations(self, *, run_id: str, thread_id: str,
                               actor_user_id: str, execution_token: str) -> None: ...
    def settle(self, *, run_id: str, actor_user_id: str, execution_token: str | None, status: str, error_code: str | None) -> None: ...
    def recover(self) -> list[str]: ...
