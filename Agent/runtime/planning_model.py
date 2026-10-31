"""每个模型步骤刷新规划引导；草稿仓储仍是唯一权威状态。"""
from Agent.core.contracts import ContextOutput, ErrorCode
from .errors import HarnessRuntimeError
from Agent.prompts.travel_assistant_v1 import travel_assistant_instruction
from Agent.context.step_context import assemble_step


class PlanningStateModel:
    def __init__(self, inner, guidance_provider):
        self._inner = inner
        self._guidance_provider = guidance_provider

    def _project(self, request):
        # 审阅的事实来自已固定的交付包；重新加载主工作稿会混入另一版本，
        # 并把主规划指令带进审阅。显式隔离仍调用同一个底层模型与预算。
        if request.context_mode == "isolated":
            return request
        if not request.actor_user_id or not isinstance(request.context, ContextOutput):
            return request
        try:
            guidance = self._guidance_provider(request.thread_id, request.actor_user_id)
            guidance = travel_assistant_instruction() + "\n\n" + (guidance or "")
            projected = assemble_step(request, guidance,
                project_execution=not callable(getattr(self._inner, "prepare_context", None)))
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
