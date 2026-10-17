"""分日决策交给模型；交通事实由领域引擎查询，不由文案生成。"""
import json

from Agent.runtime.loop.controlled_model_stage import complete_model_stage
from Agent.domain.itinerary.model_day_plan import parse_day_plan
from Agent.core.contracts import ErrorCode
from Agent.runtime import HarnessRuntimeError


# 输出契约（与解析器 parse_day_plan 成对，不放进可复用的工作流知识里）
_OUTPUT_CONTRACT = """只输出 JSON：{"days":[{"stop_ids":["给定ID"],"start_time":"09:00",
"theme":"当天主线和可选建议（计划外建议用条件句表达，不要写「未核实」字样）",
"visit_minutes":{"给定ID":75},
"meal_note":"当日餐饮安排或建议（可选；可引用 stops 中 nearby_food 的真实店名；计划外建议同样用条件句，不要写「未核实」字样）"}]}。
days 长度为总天数，按日期顺序；没有主项目的日 stop_ids=[]、visit_minutes={}、meal_note 可省略，
theme 仍须说明当天安排或可选建议。不要输出 Markdown 或其他字段。"""


class ModelDayPlanner:
    def __init__(self, *, model, limits):
        self._model, self._limits = model, limits

    async def arrange(self, context, *, run_id, thread_id, actor_user_id, is_cancelled):
        prompt = json.dumps(context, ensure_ascii=False)
        feedback = ""
        for _ in range(2):
            raw = await complete_model_stage(
                model=self._model, limits=self._limits, system=_OUTPUT_CONTRACT,
                prompt=prompt + feedback, stage="day_planning", run_id=run_id,
                thread_id=thread_id, actor_user_id=actor_user_id, is_cancelled=is_cancelled,
            )
            try:
                text = raw.strip()
                if text.startswith("```") and text.endswith("```"):
                    text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
                return parse_day_plan(json.loads(text),
                                      allowed_ids=[item["heritage_id"] for item in context["stops"]],
                                      day_count=context["day_count"])
            except (ValueError, TypeError, KeyError) as error:
                # 格式修复一次，不把上游原文/异常或无效输出放入错误响应。
                reason = str(error) if isinstance(error, ValueError) else "字段或值类型不符"
                feedback = "\n上次输出校验未通过：" + reason + "。请按要求重新输出完整 days。"
        raise HarnessRuntimeError.from_error(
            code=ErrorCode.MODEL_PROVIDER_REJECTED,
            message="每日安排尚未形成有效结果，请继续讨论或重试，未改写原行程",
        )
