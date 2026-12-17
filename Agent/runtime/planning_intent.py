"""Conservative startup routing for requests to arrange a whole trip."""

import re


_FULL_TRIP = re.compile(
    r"^(?:(?:请|先|能否|能不能|可以|可不可以)?(?:帮我(?:们)?|给我(?:们)?|替我(?:们)?)(?:先)?"
    r"|(?:我(?:们)?想|我(?:们)?要)(?:请你)?|(?:请|先))"
    r"(?:安排|规划|设计|拟定|排)(?:一下|一份)?.{0,80}(?:行程|旅行路线|[0-9一二两三四五六七八九十]+日游)"
)
_SPECIFIC_DAY = re.compile(r"第\s*[0-9一二两三四五六七八九十]+\s*[天日]|最后[一1]天|返程当天")
_ARRANGE_NOW = re.compile(
    r"^(?:好[，,、 ]*)?(?:那(?:就)?|就)?(?:先)?(?:帮我(?:们)?)?"
    r"(?:排出来|把行程排出来|排一下(?:行程)?|开始(?:排(?:行程)?|安排(?:行程)?|规划(?:行程)?))[吧嘛]?$"
)
_CONTINUE_TRIP = re.compile(r"^(?:请)?继续(?:规划|排行程|安排(?:行程)?|把行程补(?:齐|完))吧?$")
_REFINE_SHORT = re.compile(r"^(?:请)?继续(?:完善|补充|细化|优化|调整|修改|更新)")
_REFINE_NEGATIVE = re.compile(
    r"(?:不要|不用|别|先不|暂时不|不需要|无需).{0,8}"
    r"(?:修改|调整|更新|完善|补充|细化|优化|重排|改动|改|换|删|挪|移)")
_REFINE_CONSULT = re.compile(
    r"(?:怎么|如何|为什么|为何|是什么|什么意思|有什么区别|介绍一下|解释一下|"
    r"讲讲|说说|告诉我|有啥区别|有何区别|有没有|哪里|哪些)")
_REFINE_EXPLICIT_REQUEST = re.compile(
    r"(?:请|帮我|给我|麻烦)(?:直接|马上|现在|再)?"
    r"(?:把|将|完善|补充|补全|细化|优化|修改|调整|更新|重排|改|换|删|挪|移|安排|规划)")
_REFINE_REQUEST = re.compile(
    _REFINE_EXPLICIT_REQUEST.pattern
    + r"|(?:能|能否|可以).{0,6}(?:帮我|给我|请|把|将|"
      r"改去|改成|改为|换成|换到|调整到|调到|移[到至]|挪[到至]|"
      r"删掉|去掉|加上|增加|补上|补齐|重排)")
_REFINE_MODIFIER = (
    r"(?:完善|补充|补全|细化|优化|修改|调整|更新|重排|重新(?:规划|安排|排)|"
    r"删掉|删除|去掉|添加|增加|补上|加一个|加上|加进|改成|改为|换成|改到|换到|调到|移[到至]|挪[到至]|"
    r"改|换|删|挪|移)")
_REFINE_TARGET = (
    r"(?:行程|安排|计划|路线|日程|返程|交通|第\s*[0-9一二两三四五六七八九十]+\s*[天日]|"
    r"酒店|住宿|午餐|晚餐|早餐|餐饮|餐厅|演出|活动|景点|地点|房间)")
_REFINE_PROXIMITY = re.compile(
    _REFINE_MODIFIER + r".{0,14}" + _REFINE_TARGET
    + r"|" + _REFINE_TARGET + r".{0,14}" + _REFINE_MODIFIER)
_REFINE_QUESTION = re.compile(r"(怎么|如何|为什么|是否|能不能|可不可以|要不要|吗|有没有)")


def itinerary_request(text: str) -> str:
    """Return a bounded intent hint. A short reply still needs conversation state."""
    text = text.strip().rstrip("。！!？?，, ")
    if _CONTINUE_TRIP.fullmatch(text):
        return "continue_trip"
    if text in {"继续", "请继续", "继续吧", "接着来", "接着做吧"}:
        return "continue_previous"
    if _REFINE_SHORT.search(text) and not _REFINE_NEGATIVE.search(text):
        return "refine_trip"
    if (_REFINE_PROXIMITY.search(text)
            and not _REFINE_NEGATIVE.search(text)
            and not (_REFINE_CONSULT.search(text) and not _REFINE_EXPLICIT_REQUEST.search(text))
            and not (_REFINE_QUESTION.search(text) and not _REFINE_REQUEST.search(text))):
        return "refine_trip"
    if _ARRANGE_NOW.fullmatch(text):
        return "arrange_now"
    if _FULL_TRIP.search(text) and not _SPECIFIC_DAY.search(text):
        return "new_trip"
    return ""


#: 句中出现明确的行程事实修改动词（用于混合“修改…然后生成攻略”的守卫）。
_ITINERARY_CHANGE = re.compile(
    r"(?:把|将).{1,24}?(?:改成|改为|换成|换到|改到|调到|调整到|变成|删掉|去掉|"
    r"取消|加进|加入|增加|减少)"
    r"|(?:改|调整|换成|下调|上调|减少|增加|删掉|取消|加一个|省一点|便宜)"
    r".{0,16}(?:午餐|晚餐|早餐|住宿|酒店|房间|活动|景点|时间|价格|预算|人数|车辆|行程|"
    r"第[一二三四五六七八九十0-9]+天)"
    r"|(?:午餐|晚餐|早餐|住宿|酒店|房间|活动|景点|时间|价格|预算|人数|车辆|行程|"
    r"第[一二三四五六七八九十0-9]+天).{0,16}(?:改|调整|换成|下调|上调|减少|增加|"
    r"删掉|取消|省一点|便宜)")
_ITINERARY_NEGATIVE = re.compile(
    r"(不要|不用|别|先不|不需要).{0,6}(改|调整|换|动)")


def itinerary_change_requested(text) -> bool:
    value = str(text or "")
    if _ITINERARY_NEGATIVE.search(value):
        return False
    return bool(_ITINERARY_CHANGE.search(value))


def edit_requested(text: str) -> bool:
    """请求是否包含要落地到工作稿的修改/排程意图（含“修改后生成攻略”）。

    咨询问句（怎么改/如何调整等）不算编辑意图；含明确动作/祈使由
    ``itinerary_request`` 先判为 refine/new/arrange。
    """
    value = str(text or "")
    intent = itinerary_request(value)
    if intent in {"refine_trip", "new_trip", "arrange_now"}:
        return True
    if (re.match(r"^(?:请)?(?:继续|接着)(?:规划|排行程|安排行程|完善|补全|补充|细化|优化|修改|调整)", value)
            and not _REFINE_QUESTION.search(value)):
        return True
    if itinerary_change_requested(value):
        if _REFINE_CONSULT.search(value) or re.search(
                r"是否|能不能|可不可以|要不要|有没有", value):
            return False
        # 明确祈使的“改…然后生成攻略，可以吗？”是混合请求，不能因句尾问号
        # 降级为纯报告/纯咨询；无祈使的问句仍按咨询处理。
        if _REFINE_QUESTION.search(value):
            return bool(re.search(r"(?:把|将|帮我|给我|请|麻烦)", value))
        return True
    return False
