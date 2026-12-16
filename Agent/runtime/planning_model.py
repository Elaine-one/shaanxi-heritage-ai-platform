"""每个模型步骤刷新规划引导；草稿仓储仍是唯一权威状态。"""
from Agent.core.contracts import ContextOutput, ErrorCode
from .errors import HarnessRuntimeError
from Agent.prompts.travel_assistant_v1 import (
    travel_assistant_core_instruction,
    travel_assistant_date_reminder,
)
from Agent.context.step_context import assemble_step
from .model import TURN_CLAIM_TOOL_NAME

#: 终答声明协议的一次性输入契约：工具描述只说明“是什么”，这里补上
#: “本 Run 何时必须提交”。只在请求显式启用协议时注入，且走动态 reminder
#: 通道（不影响静态核前缀）；失败后的具体纠正仍由内核 nudge 承担。
_TURN_CLAIM_REMINDER = (
    "终答声明协议已启用：若本轮给出最终答复，必须同时只调用 "
    f"{TURN_CLAIM_TOOL_NAME} 提交一次结构化声明（changed/no_change/answer_only），"
    "不得与其它工具同轮；它不是保存操作，保存状态仍以系统回执为准。"
)


class PlanningStateModel:
    def __init__(self, inner, guidance_provider, *, character_limit=None):
        self._inner = inner
        self._guidance_provider = guidance_provider
        self._character_limit = character_limit

    def _project(self, request):
        # 审阅的事实来自已固定的交付包；重新加载主工作稿会混入另一版本，
        # 并把主规划指令带进审阅。显式隔离仍调用同一个底层模型与预算。
        if request.context_mode == "isolated":
            return request
        if not request.actor_user_id or not isinstance(request.context, ContextOutput):
            return request
        try:
            # 报告任务与规划任务职责隔离：报告阶段不注入规划草稿/update_draft
            # guidance（工作稿由 read_working_draft 读取，任务注记提供事实与
            # 研究摘要），避免规划话术和整份草稿 JSON 在报告每步重复占用上下文。
            guidance = (None if getattr(request, "task_key", None) == "report"
                        else self._guidance_provider(
                            request.thread_id, request.actor_user_id))
            # T2-4：静态核与动态部分分离——core 段逐字节稳定（provider 前
            # 缀缓存计费基础，§8.2.g）；日期与规划 guidance 走 reminder 通
            # 道（独立 system 消息、稳定次序，原位替换不破坏静态核前缀）。
            reminders = [travel_assistant_date_reminder()]
            if getattr(request, "turn_claim_enabled", False):
                reminders.append(_TURN_CLAIM_REMINDER)
            if guidance:
                reminders.append(guidance)
            projected = assemble_step(request, travel_assistant_core_instruction(),
                reminders=reminders,
                project_execution=not callable(getattr(self._inner, "prepare_context", None)),
                character_limit=self._character_limit)
        except Exception:
            raise HarnessRuntimeError.from_error(
                code=ErrorCode.VALIDATION_ERROR,
                message="规划状态读取失败，请稍后重试",
            ) from None
        return projected

    async def prepare_context(self, request, *, force: bool = False):
        # force 通道必须贯通（组二审核 P1-1）：T2-7 超窗恢复的
        # ``prepare_context(force=True)`` 打在最外层 wrapper 上——不转发
        # 会在生产装配下 TypeError，整条恢复路径不可达。
        prepare = getattr(self._inner, "prepare_context", None)
        return (await prepare(self._project(request), force=force)
                if callable(prepare) else request)

    async def step(self, request):
        return await self._inner.step(self._project(request))
