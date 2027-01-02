# -*- coding: utf-8 -*-
"""预算与墙钟纯函数策略。

包含段预算、规划档工具轮上限、单步输出派生、墙钟 floor/续跑预留、
``budget_tight``、``finalizing`` 与「再走一步」资格谓词。全部为纯函数，
只读入参；常数来源 ``RuntimeLimitsConfig``（core）。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from Agent.core.contracts import utc_now


def _deadline(state: Mapping[str, Any]) -> datetime:
    """状态中的执行截止时间（ISO 字符串 → datetime；checkpoint 边界）。"""
    return datetime.fromisoformat(str(state["deadline"]))


def _segment_budget(rt, state, task) -> int:
    """读取当前执行段的 token 预算。

    报告任务采用任务预算。普通对话采用 model_token_budget，规划工具或
    规划技能的成功回执激活 planning_token_budget。已用额度继续累计。
    """
    if task is not None:
        # 已用量含进入任务前的规划成本。共享额度的任务在激活时固定累计
        # 上限，不能每次重建契约都赠送新额度，也不能倒扣掉已用的规划量。
        if not getattr(task, "share_planning_budget", False):
            return task.token_budget
        if state.get("task_policy_key") == task.key:
            return int(state.get("task_token_budget") or task.token_budget)
        planning = getattr(rt.limits, "planning_token_budget", None)
        if not state.get("planning_active") or not planning:
            return task.token_budget
        # 交互恢复后规划额度从新段起算，仍按整个 Run 的累计值记账。
        base = int(state.get("segment_token_base") or 0)
        spent = int(state.get("total_tokens") or 0)
        return min(base + int(planning), spent + task.token_budget)
    if state.get("planning_active") and rt.limits.planning_token_budget:
        return int(rt.limits.planning_token_budget)
    return int(rt.limits.model_token_budget)


def derived_output_limit(remaining_tokens: int) -> int:
    """单步输出上限由剩余段预算派生（下限 4096、上限 16384）。

    固定 8192 与段预算脱钩：规划段预算动辄数十万，多日行程的单次终答
    天然超过该值而触顶。派生值取剩余预算的四分之一，封顶 16384 保证
    输入+输出预留不轻易越过模型窗口；仍触顶时由续写机制接续。
    """
    if remaining_tokens <= 0:
        return 4096
    from Agent.runtime.models.model_capabilities import CONTENT_STEP_CAP_TOKENS
    return max(4096, min(CONTENT_STEP_CAP_TOKENS, int(remaining_tokens) // 4))


def _tool_round_limit(rt, state, task=None) -> int:
    """规划段的工具轮上限可与普通问答不同。

    TaskPolicy 的额度优先（报告任务有自己的轮数）；否则规划段取
    ``max_planning_tool_rounds``，但绝不把运行中的上限调低（恢复现场可能
    已经带着更高的 task 值）。普通段仍是 ``max_tool_rounds``。
    """
    if task is not None:
        return int(task.tool_rounds)
    base = int(state.get("tool_round_limit") or rt.limits.max_tool_rounds)
    if state.get("planning_active"):
        return max(base, int(rt.limits.max_planning_tool_rounds))
    return base


#: 续跑/收尾的墙钟预留（与 deadline_nudge 同一口径，30–90s）：模型单步延迟
#: 实测 30–100s，剩余不足该预留时再续跑只会被 deadline 截断并丢失已经保存
#: 的成果/终答（曾观测到剩余 <40s 仍续两步、最后一步被墙钟杀死的丢失案例）。
def _continuation_reserve_seconds(rt) -> float:
    wall = float(getattr(getattr(rt, "limits", None), "wall_clock_deadline_seconds", 0) or 0)
    if wall <= 0:
        return 30.0
    return max(30.0, min(90.0, wall * 0.2))


def _wall_clock_call_limits(rt, deadline, base_output_limit: int) -> tuple[bool, int]:
    """墙钟闸门：剩余不足安全下限则不发起下一次模型调用。

    只做“是否还有时间发起一次调用”的闸门，不按保守吞吐压缩单步输出
    上限；单步输出由预算派生的 ``base_output_limit`` 决定，避免慢推理模型
    的 reasoning 挤占正文或工具参数额度。
    """
    wall = float(getattr(getattr(rt, "limits", None), "wall_clock_deadline_seconds", 0) or 0)
    # 极小墙钟（测试/受控场景）下限不得高于总预算的一半，否则首次调用即被拦。
    floor = min(max(20.0, min(45.0, wall * 0.08)), wall * 0.5) if wall > 0 else 20.0
    remaining = (deadline - utc_now()).total_seconds()
    return _wall_clock_limits_for_remaining(remaining, floor, base_output_limit)


def _wall_clock_limits_for_remaining(remaining: float, floor: float,
                                     base_output_limit: int) -> tuple[bool, int]:
    base = max(1, int(base_output_limit or 4096))
    if remaining <= floor:
        return True, 0
    return False, base


def _budget_tight_for_next_tool_round(
        rt, *, token_budget: int, segment_used: int) -> bool:
    """非任务轮：预计本步之后剩余额度难以支撑下一轮模型调用时返回 True。

    早期只在累计用量 >80% 时提醒，但工具结果/上下文较大时，单次预留
    就需要数万 token，可能在 70% 用量时下一次调用直接撞预留不足而被迫
    中止。这里用最近一次真实 prompt 规模 + 本步最小受控输出（含模型推理
    预留）估算本步后余额；不足一轮时提前关闭工具面，让模型基于已有信息
    直接作答，而不是再发起工具后无额度收尾。
    """
    receipts = getattr(rt, "usage_receipts", None)
    last_prompt = getattr(receipts, "last_settled_prompt_tokens", None)
    if (isinstance(last_prompt, bool) or not isinstance(last_prompt, int)
            or last_prompt <= 0):
        return False
    prompt_estimate = last_prompt + 4096
    from Agent.runtime.models.model_capabilities import resolve_provider_output_tokens
    min_output = resolve_provider_output_tokens(rt.model, 4096)
    remaining = max(0, int(token_budget) - int(segment_used))
    after = remaining - (prompt_estimate + min_output)
    return after < (prompt_estimate + min_output)


def is_finalizing(task, *, token_budget: int, total_tokens: int,
                  model_step_limit: int, model_steps: int,
                  deadline, now=None) -> bool:
    """任务收尾预留判定：token/步数/墙钟任一进入预留区间即为 True。

    无任务时恒 False。``now`` 仅用于确定性测试，生产调用保持默认。
    """
    if task is None:
        return False
    moment = now or utc_now()
    return bool(
        token_budget - total_tokens <= task.reserve_tokens
        or model_step_limit - model_steps <= task.reserve_steps
        or (deadline - moment).total_seconds() <= task.reserve_seconds)


def _can_continue_one_more_step(rt, state: Mapping[str, Any], *, model_steps: int,
                                total_tokens: int, task: Any = None) -> bool:
    """所有「再走一步」类续跑（补稿/补文/续写/任务提示）的统一资格谓词。

    步数、工具轮、段预算、墙钟四项全查；任一项不满足即不再跳回模型，
    由各分支既有终态兜底收尾。禁止各分支再手写子集检查——子集不一致
    会让续跑跳进下一步的硬限额失败（FAILED），已投影正文与终态分叉。
    """
    # 段已用与模型节点同一口径（续跑时扣除 segment_token_base），
    # 避免谓词比硬门更严而少给一次续跑。
    segment_used = (total_tokens if task else max(
        0, total_tokens - int(state.get("segment_token_base", 0) or 0)))
    return (model_steps < int(state.get("model_step_limit", rt.limits.max_model_steps))
            and int(state.get("tool_rounds", 0)) < _tool_round_limit(rt, state, task)
            and segment_used < _segment_budget(rt, state, task)
            and (_deadline(state) - utc_now()).total_seconds()
                  > _continuation_reserve_seconds(rt))
