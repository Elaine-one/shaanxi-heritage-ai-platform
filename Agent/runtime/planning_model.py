"""每个模型步骤刷新规划引导；草稿仓储仍是唯一权威状态。"""
from Agent.core.contracts import ContextOutput, ErrorCode
from .errors import HarnessRuntimeError
from .model_capabilities import resolve_provider_output_tokens
from Agent.prompts.travel_assistant_v1 import (
    travel_assistant_core_instruction,
    travel_assistant_date_reminder,
)
from Agent.context.step_context import assemble_step
class PlanningStateModel:
    def __init__(self, inner, guidance_provider, *, character_limit=None):
        self._inner = inner
        self._guidance_provider = guidance_provider
        self._character_limit = character_limit

    @property
    def capabilities(self):
        """模型能力透传（与内层 ProviderRuntimeModel 同一份能力配置）。"""
        return getattr(self._inner, "capabilities", None)

    def provider_output_tokens(self, content_tokens: int) -> int:
        return resolve_provider_output_tokens(self._inner, content_tokens)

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
            if guidance:
                reminders.append(guidance)
            projected = assemble_step(request, travel_assistant_core_instruction(),
                reminders=reminders,
                project_execution=not callable(getattr(self._inner, "prepare_context", None)),
                character_limit=self._character_limit)
        except Exception as exc:
            # 静默吞掉原始异常会让真机故障无法取证（2026-12-18 journey：
            # 连续 5 次"规划状态读取失败"无一例留下根因）。只记录类型与
            # 栈帧位置：异常消息可能带 pydantic input_value 等用户内容。
            import logging as _logging
            import traceback as _traceback
            _logging.getLogger(__name__).error(
                "planning guidance read failed: %s\n%s", type(exc).__name__,
                "".join(_traceback.format_tb(exc.__traceback__))[-2000:])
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
