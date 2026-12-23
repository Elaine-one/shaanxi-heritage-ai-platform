"""Domain-neutral task limits and authoritative completion, injected by composition."""
import re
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

    def __post_init__(self):
        if self.input_state is not None:
            object.__setattr__(self, "input_state", freeze_immutable_value(dict(self.input_state)))


_UNSAFE_SUCCESS_CLAIM = re.compile(
    r"(?:已|已经)(?:帮你|为你|替你)?[^，。！？\n]{0,16}"
    r"(?:保存|修改(?!建议|方案|意见|思路)|更新|生成|改好|改完|"
    r"调整(?!建议|方案|意见|思路)|完成|写好|处理(?!建议|方案)|添加|删除|写入|落稿)|"
    r"(?:帮你|为你|替你|把|将)[^，。！？\n]{0,12}"
    r"(?:改好|改完|调整好|保存好|修改好|更新好|写好|处理好了|搞定|落稿)了(?![吗么？?])|"
    r"(?:改好|改完|调整好|保存好|修改好|更新好|写好|搞定|落稿)了(?![吗么？?])")
_REFUSAL_MARKER = re.compile(
    r"(?:尚未|未|没有|没|暂未|暂不)(?:成功)?(?:保存|修改|更新|生成|完成|改好|改完|调整|写入|下载)|"
    r"(?:无法|不能|未能|没能)(?:直接|自动|立即|一次性)?"
    r"(?:保存|修改|更新|生成|完成|改好|改完|调整|写入|下载)|"
    r"保存失败|修改失败|更新失败|生成失败|改稿失败|未生效|没有生效|"
    r"还没(?:有)?(?:保存|修改|更新|完成|生成)|"
    r"改好了吗|保存了吗|完成了吗")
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
    """报告任务的终态可见正文：优先保留模型自然终答，摘要只补事实。

    保存态（complete/partial/needs_decision）不再用固定摘要覆盖模型正文：
    模型会自然说明本轮实际做了什么、改了什么、还有什么待确认，两个不同
    请求不应得到同一句模板话术。完整保存直接保留正文；非完整保存时，
    若正文没有提到限制，再补一行真实状态摘要（正文仍在前）。
    未保存/失败态保持原逻辑：正文为空或不含回执支持的成功宣言时用摘要。
    """
    summary = str(task.summary or "").strip()
    visible = str(model_content or "").strip()
    if not visible:
        return summary
    if task.status in {"complete", "partial", "needs_decision"}:
        if task.status == "complete":
            return visible
        # 非完整保存：正文保留在前，真实状态摘要始终补上（正文里的“无法…”
        # 可能说的是别的事，不能据此丢掉评估结论）。
        if summary and summary not in visible:
            return f"{visible}\n\n{summary}"
        return visible
    if _UNSAFE_SUCCESS_CLAIM.search(visible) and not _REFUSAL_MARKER.search(visible):
        return summary
    if summary and summary not in visible:
        return f"{visible}\n\n{summary}"
    return visible


def visible_claim_correction(text: str, receipts: Mapping[str, Any] | None = None) -> str | None:
    """Deterministic fact note when model prose claims a save/edit that the
    Run's real tool receipts do not support.

    Returns ``None`` when no correction is needed (no success claim, an
    explicit negation is present, or a successful write receipt exists).
    The note is factual and appendable; it never invents change details.
    """
    visible = str(text or "")
    if not visible.strip() or not _UNSAFE_SUCCESS_CLAIM.search(visible):
        return None
    data = receipts if isinstance(receipts, Mapping) else {}
    unresolved = data.get("unresolved_edit_failures") or []
    if isinstance(unresolved, (list, tuple)):
        unresolved = [item for item in unresolved
                      if isinstance(item, Mapping) and not item.get("stale")]
    # 失败/未消解回执是权威事实：即使用户正文夹带“上一版/原稿/未保存”
    # 等词，也不能让虚假成功声明通过而不加事实说明。
    if isinstance(unresolved, (list, tuple)) and unresolved:
        return ("（系统核对：本轮有部分行程修改未成功保存，当前行程不包含这些未保存的改动；"
                "若上文提到“已保存”，仅指已成功落稿的部分，请以实际保存的版本为准。）")
    if data.get("write_status") == "failed":
        return ("（系统核对：本轮最后一次行程修改未保存成功，"
                "当前行程仍以最近一次成功保存的版本为准。）")
    if data.get("write_status") == "ok" and isinstance(data.get("write"), Mapping):
        return None
    if _REFUSAL_MARKER.search(visible):
        return None
    return "（系统核对：本轮没有成功保存的行程修改，当前行程未发生变化。）"


class TaskPolicy(Protocol):
    def current(self, *, run_id: str, thread_id: str, actor_user_id: str, execution_context) -> TaskContract | None: ...
    def activate_run(self, *, run_id: str, thread_id: str, actor_user_id: str,
                     execution_token: str, execution_context) -> None: ...
    def rebind_open_operations(self, *, run_id: str, thread_id: str,
                               actor_user_id: str, execution_token: str) -> None: ...
    def settle(self, *, run_id: str, actor_user_id: str, execution_token: str | None, status: str, error_code: str | None) -> None: ...
    def recover(self) -> list[str]: ...
