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
    r"(已保存|已经保存|已保存好|已修改|已经修改|已改好|已经改好|改好了|"
    r"已调整|已经调整|已生成|已经生成|已更新|已经更新|已完成|已经完成|"
    r"可以下载|可下载|已(?:经)?[^，。！？\n]{0,8}(?:保存|修改|更新|生成|改好|完成))")
_REFUSAL_MARKER = re.compile(
    r"(未保存|没有保存|没有成功|未能|不能|不保存|无法|尚未|保存失败|需要先|"
    r"回规划对话|工作稿|上一版|上一份|此前|先前|上次|原有|原稿|历史)")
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
    """报告任务的终态可见正文：保留模型最后解释，再补任务状态摘要。

    保存态以任务摘要为状态权威；未保存/失败态保留模型解释，只有在正文
    不含成功宣言时才追加摘要，避免把模型自称“已保存”当成事实，也避免
    刷新会话后只剩一句通用摘要。
    """
    summary = str(task.summary or "").strip()
    if task.status in {"complete", "partial", "needs_decision"}:
        return summary
    visible = str(model_content or "").strip()
    if not visible:
        return summary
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
    if _REFUSAL_MARKER.search(visible):
        return None
    data = receipts if isinstance(receipts, Mapping) else {}
    unresolved = data.get("unresolved_edit_failures") or []
    if isinstance(unresolved, (list, tuple)) and unresolved:
        return ("（系统核对：本轮还有行程修改未成功保存，当前行程不包含这些未保存的改动；"
                "请以实际保存的版本为准。）")
    if data.get("write_status") == "ok" and isinstance(data.get("write"), Mapping):
        return None
    if data.get("write_status") == "failed":
        return ("（系统核对：本轮最后一次行程修改未保存成功，"
                "当前行程仍以最近一次成功保存的版本为准。）")
    return "（系统核对：本轮没有成功保存的行程修改，当前行程未发生变化。）"


class TaskPolicy(Protocol):
    def current(self, *, run_id: str, thread_id: str, actor_user_id: str, execution_context) -> TaskContract | None: ...
    def activate_run(self, *, run_id: str, thread_id: str, actor_user_id: str,
                     execution_token: str, execution_context) -> None: ...
    def rebind_open_operations(self, *, run_id: str, thread_id: str,
                               actor_user_id: str, execution_token: str) -> None: ...
    def settle(self, *, run_id: str, actor_user_id: str, execution_token: str | None, status: str, error_code: str | None) -> None: ...
    def recover(self) -> list[str]: ...
